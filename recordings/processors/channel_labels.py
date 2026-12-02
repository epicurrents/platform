"""Canonical channel-label normalisation.

Derives a canonical channel name (and refines the signal type) from a raw EDF/BDF
channel label so every downstream consumer (BIDS export / ``to_bids``, spike
detectors, the YASA remontage, the MNE forward model) shares one canonical name instead of
each re-implementing affix-stripping and nomenclature mapping. ``canonicalise_label``
is the EEG 10-10 primitive; ``classify_channel`` wraps it and the conservative
EOG/EMG/EKG resolvers to return ``(signal_type, canonical_label)``.

Pure and dependency-light: a function of ``(label, signal_type)`` with no Django
or I/O imports, so it is exhaustively unit-testable and safe to call on the ingest
hot path. This module itself never mutates anything — ``canonical_label`` is a
derived view recomputed on every reprocess, so it cannot drift from ``label``.
(The ingest de-identification pass in ``processors/edf.py`` *writes* the canonical
names into the stored file's labels; that mutation lives there, not here.)

Design:

* **Vocabulary is the filter.** A label is canonicalised only if it resolves to a
  known 10-10 electrode; anything else returns ``''``.  Known non-EEG signal types
  (EMG/EOG/EKG) are excluded up front, but the gate is deliberately *not*
  ``signal_type == 'eeg'``: many clinical EDFs label EEG channels bare (``Fp1``,
  ``C3``) so their inferred type is ``''`` — the vocabulary still resolves them.
* **Old→new rename covers the unambiguous position renames only** — T3→T7, T4→T8,
  T5→P7, T6→P8.  A1/A2 (earlobe reference sites) are kept **verbatim**, never
  remapped to the mastoid positions M1/M2 — that conflates physically distinct
  locations.  A future label-alias system is the home for A1↔M1 interchangeability.
* **Reference vs bipolar suffix.** For a ``PRIMARY-SUFFIX`` label, a suffix that is
  a known reference (``Ref``/``AVG``/``A1``/``A2``/``M1``/``M2``/``Cz``…) is stripped
  and the primary canonicalised (referential montage); a suffix that is itself a
  scalp electrode is a genuine bipolar derivation and both sides are canonicalised
  into ``A-B`` (referential conversion, if ever needed, is a downstream remontage
  concern, not this layer's). A reference may also follow whitespace (``Fp1 Ref``),
  but only a known reference word does: a multi-word label stays one token.
* **Marks are not sites.** Trailing primes (``C3'``) and the ``+`` of an
  amplifier's positive input (``Fp1+``) are dropped from every token.
* **A prefix names a modality or an input, and only the first is evidence.**
  ``EEG``/``EMG``/``EOG`` say what the signal is. ``POL`` and ``ECG``/``EKG`` followed
  by a further token are generic input prefixes some systems write before every
  polygraphic or spare input (``POL T9``, ``ECG EOG+``); the rest of the label is
  classified on its own, so a spare-input electrode stays an electrode.
* **Stored labels read back as themselves.** Every canonical name, re-classified
  from its own text the way a consumer of the stored file does, resolves to the
  same type and name — which is why a bare ECG lead (``II``) is recognised as
  cardiac: it is the form a lead is stored under.
* **Unresolved EEG labels return ``''``** — never a guess.  The backfill command
  counts them as a data-quality signal.
* **The 10-10 vocabulary also *withdraws* the EEG type.**  ``extract_signal_type``
  types a channel ``eeg`` on nothing more than the substring ``EEG`` appearing in
  the label, which is how ``EEG Photic-Ref`` (a photic-stimulator trace) and
  ``EEG Event-Ref`` (a marker line) come out typed as brain signal.  The gate is
  symmetric: a label claiming EEG that resolves to no 10-10 electrode is
  **demoted**, either to a recognised auxiliary role or to ``misc``.  Both
  directions use the same evidence — vocabulary membership — rather than trusting
  the substring in one direction and not the other.
* **Auxiliary roles are a vocabulary too.**  Photic, event, trigger, DC and the
  common polysomnography aux traces get controlled ``(type, canonical)`` pairs, so
  the channels that used to masquerade as EEG end up addressable by name instead of
  merely excluded.  Matching is against the *whole* label core (after the modality
  prefix and any reference suffix are stripped), never a substring — the mistake
  being fixed here.
* **The shipped vocabulary is narrow.** It reads generic English and international
  terms, and no language, vendor or site gets its spellings here. Those belong in a
  channel map, an exact table chosen for one source when its files are ingested
  (:class:`ChannelMap`). A map names channels with the names the platform ships
  (``_SHIPPED_TYPES``), so the names cover every signal worth telling apart even
  where the shipped matcher has no spelling that reaches them.
"""

from __future__ import annotations

import hashlib
import json
import logging
import re
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from functools import cache
from pathlib import Path

from recordings.processors.units import canonical_unit

logger = logging.getLogger(__name__)

# --- 10-10 electrode vocabulary (canonical casing) -------------------------
# Clinical 10-20 plus the common 10-10 extension. A1/A2 (earlobe) and M1/M2
# (mastoid) are all valid canonical tokens; they are never mapped to each other.
_TEN_TEN_ELECTRODES: tuple[str, ...] = (
    "Fp1",
    "Fpz",
    "Fp2",
    "AF7",
    "AF3",
    "AFz",
    "AF4",
    "AF8",
    "F9",
    "F7",
    "F5",
    "F3",
    "F1",
    "Fz",
    "F2",
    "F4",
    "F6",
    "F8",
    "F10",
    "FT9",
    "FT7",
    "FC5",
    "FC3",
    "FC1",
    "FCz",
    "FC2",
    "FC4",
    "FC6",
    "FT8",
    "FT10",
    "T9",
    "T7",
    "C5",
    "C3",
    "C1",
    "Cz",
    "C2",
    "C4",
    "C6",
    "T8",
    "T10",
    "TP9",
    "TP7",
    "CP5",
    "CP3",
    "CP1",
    "CPz",
    "CP2",
    "CP4",
    "CP6",
    "TP8",
    "TP10",
    "P9",
    "P7",
    "P5",
    "P3",
    "P1",
    "Pz",
    "P2",
    "P4",
    "P6",
    "P8",
    "P10",
    "PO7",
    "PO3",
    "POz",
    "PO4",
    "PO8",
    "O1",
    "Oz",
    "O2",
    "Iz",
    "Nz",
    "A1",
    "A2",
    "M1",
    "M2",
)

# Uppercased token → canonical-cased electrode, for case-insensitive lookup.
_CANONICAL_BY_UPPER: dict[str, str] = {e.upper(): e for e in _TEN_TEN_ELECTRODES}

# Old (1985 10-20) → new (10-10) rename: identical physical position, new name.
# A1/A2 are intentionally absent — see module docstring.
_OLD_TO_NEW: dict[str, str] = {"T3": "T7", "T4": "T8", "T5": "P7", "T6": "P8"}

# Suffix tokens that denote a *reference*, not a bipolar partner. Checked before
# electrode membership so referential montages (``C3-Cz``, ``C4-A1``, ``F3-M2``)
# canonicalise to their primary. Cz/A1/A2/M1/M2 are common clinical references;
# they are treated as references *only in the suffix position* — as a standalone
# channel label they resolve to themselves.
_REFERENCE_SUFFIXES: frozenset[str] = frozenset(
    {"REF", "AVG", "AVE", "AV", "LE", "CAR", "A1", "A2", "M1", "M2", "CZ", "G2", "GND", "COM", "RE", "0"}
)

# Suffix marking a platform-written derived copy of another channel: a signal-repair
# stage writes the corrected signal under the original label and preserves the
# pristine source as ``<label>_orig`` in the same file (a project's signal-repair
# middleware writes it; ``correctedChannelSuffix`` in the viewer reads it).
# Registered here so the classifier and any montage-shape detector treat these as
# derived copies by construction — a re-uploaded platform-processed file must not
# have its ``_orig`` channels mistaken for duplicate electrodes or vendor junk.
DERIVED_COPY_SUFFIX = "_orig"

# The bytes of an EDF signal label, which every name written to a stored file has to fit.
_EDF_LABEL_WIDTH = 16

#: The signal type of an accelerometer axis. No shipped name carries it: a deployment holding such recordings
#: registers its axis names, as the acc plugin does.
ACC_TYPE = "acc"

# The electrophysiological modalities: signals from tissue, with a montage.
PRIMARY_TYPES: frozenset[str] = frozenset({"eeg", "eog", "emg", "ekg"})

# Everything else a recording carries: stimulus and trigger lines, DC inputs,
# oximetry, respiration, position. Real channels that are not brain, muscle, eye or
# heart potentials — so they must never be counted as the recording's modality nor
# fed to a detector that assumes electrophysiology.
#
# ``trig``/``misc``/``resp``/``ppg``/``temp`` follow the BIDS ``channels.tsv`` type
# vocabulary (lower-cased to match the existing tokens), which already had to name
# exactly these things. ``spo2`` is ours: a sleep study reads saturation as a signal of
# its own, and we found no token for it there.
AUXILIARY_TYPES: frozenset[str] = frozenset({"trig", "misc", "resp", "spo2", "ppg", "temp"})

# Signal types (already inferred by ``extract_signal_type``) that are never EEG —
# used both to short-circuit ``canonicalise_label`` and to tell the backfill command
# that an empty ``canonical_label`` is expected rather than an unresolved electrode.
_NON_EEG_TYPES: frozenset[str] = (PRIMARY_TYPES - {"eeg"}) | AUXILIARY_TYPES | {"ecg"}

# Priors that name a specific *biological* modality. The auxiliary vocabulary defers
# to these (an EOG channel stays EOG), but not to a bare or ``eeg`` prior — and not
# to ``trig``/``misc``, so re-classifying an already-classified channel is idempotent.
_MODALITY_PRIORS: frozenset[str] = (PRIMARY_TYPES - {"eeg"}) | {"ecg"}

# Leading modality word to strip (``EEG Fp1-Cz`` → ``Fp1-Cz``). No separator is
# required after it (``EEGFp1``), and ``_`` counts as one (``EEG_Fp1-Ref``): no
# electrode or auxiliary token begins with ``EEG``, so nothing is cut short.
_MODALITY_PREFIX = re.compile(r"^\s*eeg[\s:._-]*", re.IGNORECASE)

# Generic input prefixes: words some systems write before every polygraphic or spare
# input without naming its modality — Nihon Kohden's ``POL`` (``POL T9``, ``POL DC01``)
# and the ``ECG`` BrainQuick writes before every polygraphic channel (``ECG EOG+``,
# ``ECG emg1+``, ``ECG EKG+``). The rest of the label says what the channel is. A
# separator is required, so ``ECG1`` and ``ECGL`` are never split.
_GENERIC_PREFIX = re.compile(r"^\s*(pol|ecg|ekg)[\s:._]+(?=\S)", re.IGNORECASE)

# Trailing marks a vendor appends to a token: primes (see ``_PRIME_SUFFIX``) and the
# ``+`` marking an amplifier's positive input (``Fp1+``, ``ECG EOG+``). Neither names
# a different site, so both are dropped wherever a token is resolved.
_TRAILING_MARKS = re.compile(r"['+]+$")

# Trailing prime marks (``C3'``): modified-position notation from some vendor
# exports and neonatal montages. Normalised away on resolution (``C3'`` → ``C3``):
# a primed montage never coexists with its unprimed originals in the same file —
# the primes *are* the montage — so stripping loses nothing within a recording,
# while a preserved ``C3'`` canonical would be unknown to every downstream
# consumer (forward model, detectors, BIDS export) and the prime convention is
# itself a site fingerprint. The primed original survives in the author-private
# ``source_label``. A pathological file carrying both ``C3`` and ``C3'``
# collides after normalisation and falls into the standard duplicate handling
# (first kept, rest demoted to ``MISC_<n>``, layout flagged ``mixed``).
_PRIME_SUFFIX = re.compile(r"'+$")


def is_non_eeg_type(signal_type: str) -> bool:
    """True when *signal_type* is a known non-EEG type (EMG/EOG/EKG/ECG/trig/misc).

    Used by the backfill command to decide whether an empty ``canonical_label``
    is expected (non-EEG) or an unresolved EEG label worth surfacing.
    """
    return signal_type.lower() in _NON_EEG_TYPES


def is_auxiliary_type(signal_type: str) -> bool:
    """True when *signal_type* is an auxiliary (non-electrophysiological) role.

    Callers that summarise a recording — "what modality is this?", "which channels
    can a detector see?" — must exclude these, or a file whose EEG labels are all
    non-standard will report itself as a ``misc`` recording.
    """
    return signal_type.lower() in AUXILIARY_TYPES


def _strip_marks(token: str) -> str:
    """Return *token* without surrounding whitespace and its trailing marks (``_TRAILING_MARKS``)."""
    return _TRAILING_MARKS.sub("", token.strip()).strip()


def _label_parts(label: str) -> list[str]:
    """Split *label*, without its EEG prefix, into its primary and any suffix, marks stripped.

    A suffix follows a hyphen or colon (``Fp1-Ref``, ``Fp1-F7``, ``C4:M1``) or whitespace, the
    latter only when the trailing word is a known reference (``Fp1 Ref``, ``Fp1 A1``) — so a
    multi-word label such as ``Resp Chest`` or ``EMG L Tib`` stays one part. Returns ``[]`` when
    nothing is left.
    """
    text = _MODALITY_PREFIX.sub("", label.strip())
    parts = [p for p in re.split(r"[-:]", text) if p.strip()]
    if len(parts) == 1:
        words = parts[0].split()
        if len(words) > 1 and _strip_marks(words[-1]).upper() in _REFERENCE_SUFFIXES:
            parts = [" ".join(words[:-1]), words[-1]]
    return [stripped for stripped in (_strip_marks(p) for p in parts) if stripped]


def _resolve_token(token: str) -> str | None:
    """Return the canonical 10-10 name for a single electrode *token*, or None.

    Trailing primes and polarity marks are normalised away (``C3'`` → ``C3``, ``Fp1+`` → ``Fp1``)
    — see ``_PRIME_SUFFIX`` and ``_TRAILING_MARKS``.
    """
    up = _strip_marks(token).upper()
    if not up:
        return None
    up = _OLD_TO_NEW.get(up, up)
    return _CANONICAL_BY_UPPER.get(up)


def canonicalise_label(label: str, signal_type: str = "") -> str:
    """Return the canonical 10-10 electrode name for *label*, or ``''``.

    *signal_type* is the value inferred by
    :func:`recordings.processors.edf.extract_signal_type`; a known non-EEG type
    short-circuits to ``''``.  The function is pure and idempotent
    (``canonicalise_label(canonicalise_label(x)) == canonicalise_label(x)``).
    """
    if not label or signal_type.lower() in _NON_EEG_TYPES:
        return ""

    parts = _label_parts(label)

    if len(parts) == 1:
        return _resolve_token(parts[0]) or ""

    if len(parts) == 2:
        primary, suffix = parts
        primary_canon = _resolve_token(primary)
        if primary_canon is None:
            return ""
        if suffix.upper() in _REFERENCE_SUFFIXES:
            return primary_canon  # referential montage — reference stripped
        suffix_canon = _resolve_token(suffix)
        if suffix_canon is None:
            return ""  # neither a reference nor a known electrode → unresolved
        return f"{primary_canon}-{suffix_canon}"  # genuine bipolar derivation

    # 0 parts (empty after prefix strip) or >2 parts (not a montage we model).
    return ""


def canonicalise_label_keep_reference(label: str, signal_type: str = "") -> str:
    """Like :func:`canonicalise_label`, but keep a recognised reference suffix.

    ``EEG Fp1-A1`` → ``Fp1-A1`` where ``canonicalise_label`` returns ``Fp1``. Used by
    the ingest de-identification pass when reference stripping would make two
    channels collide on the same canonical name (``Fp1-A1`` + ``Fp1-A2``): the
    reference-preserving form keeps the labels unique and the ipsi/contra
    distinction intact. The reference token is normalised through the electrode
    table when it resolves (``CZ`` → ``Cz``) and upper-cased otherwise (``ref`` →
    ``REF``). Single-token and genuine-bipolar labels behave exactly as in
    :func:`canonicalise_label`. Pure and idempotent.
    """
    if not label or signal_type.lower() in _NON_EEG_TYPES:
        return ""

    parts = _label_parts(label)

    if len(parts) == 2:
        primary, suffix = parts
        primary_canon = _resolve_token(primary)
        if primary_canon is None:
            return ""
        if suffix.upper() in _REFERENCE_SUFFIXES:
            reference = _resolve_token(suffix) or suffix.upper()
            return f"{primary_canon}-{reference}"

    return canonicalise_label(label, signal_type)


# --- Non-EEG modality vocabularies (conservative) --------------------------
# Unlike 10-10 EEG, EOG/EMG/EKG naming is convention-based, so these map only
# well-known labels; anything else stays '' ("unclassified" — the UI shows the
# raw label). EEG is the only modality that strips a reference (``C3-Cz`` → ``C3``);
# each modality below has its own collapse rule.

_EOG_LEFT_KEYS = frozenset({"LOC", "EOGL", "LEOG", "E1", "LEFTEYE"})
_EOG_RIGHT_KEYS = frozenset({"ROC", "EOGR", "REOG", "E2", "RIGHTEYE"})

_EMG_CHIN_KEYS = frozenset({"CHIN", "CHIN1", "CHIN2", "CHIN3", "CHINZ", "SUBMENTAL"})
_EMG_CHIN_REF_KEYS = frozenset({"CHINREF"})
_EMG_LEGL_KEYS = frozenset({"LLEG", "LLEG1", "LLEG2", "LEGL", "LEGL1", "LEGL2", "LEFTLEG", "LTIB", "TIBL", "LAT"})
_EMG_LEGR_KEYS = frozenset({"RLEG", "RLEG1", "RLEG2", "LEGR", "LEGR1", "LEGR2", "RIGHTLEG", "RTIB", "TIBR", "RAT"})
_EMG_ARML_KEYS = frozenset({"LARM", "ARML"})
_EMG_ARMR_KEYS = frozenset({"RARM", "ARMR"})
_EMG_DIAPHRAGM_KEYS = frozenset({"DIAPH", "DIAPHRAGM"})
# Single-token → EMG site. Derivations (``Chin1-Chin2``) collapse to the site.
_EMG_SITE_BY_KEY = {
    **dict.fromkeys(_EMG_CHIN_KEYS, "Chin"),
    **dict.fromkeys(_EMG_CHIN_REF_KEYS, "ChinRef"),
    **dict.fromkeys(_EMG_LEGL_KEYS, "LegL"),
    **dict.fromkeys(_EMG_LEGR_KEYS, "LegR"),
    "LEG": "Leg",
    **dict.fromkeys(_EMG_ARML_KEYS, "ArmL"),
    **dict.fromkeys(_EMG_ARMR_KEYS, "ArmR"),
    **dict.fromkeys(_EMG_DIAPHRAGM_KEYS, "Diaph"),
}
# Bare labels distinctive enough to set the modality without an explicit marker.
# LAT/RAT are excluded (ambiguous bare — could be 'lateral'), and so is LEG, which
# says nothing of what was measured there; each maps only when the label already
# carries 'EMG'.
_EMG_BARE_KEYS = frozenset(_EMG_SITE_BY_KEY) - {"LAT", "RAT", "LEG"}
# The word a transducer field uses for a muscle channel the label does not place.
_EMG_TRANSDUCER = re.compile(r"\bemg\b", re.IGNORECASE)

_ECG_LEAD_CANON = {
    "I": "I",
    "II": "II",
    "III": "III",
    "AVR": "aVR",
    "AVL": "aVL",
    "AVF": "aVF",
    "V1": "V1",
    "V2": "V2",
    "V3": "V3",
    "V4": "V4",
    "V5": "V5",
    "V6": "V6",
}


def _compact(text: str) -> str:
    """Uppercase and drop all separators, for tolerant single-token matching."""
    return re.sub(r"[\s._/\\()-]", "", text).upper()


_EOG_SIDE_WORDS = {"L": "LOC", "LEFT": "LOC", "R": "ROC", "RIGHT": "ROC"}
_ECG_WORD = re.compile(r"^E[CK]G")
# ECG sides as written after the modality word (``ECG L``, ``EKG Right``).
_ECG_SIDES = {"L": "L", "LEFT": "L", "R": "R", "RIGHT": "R"}
# Limb electrodes: an ECG input, but not one side of the chest pair the montages derive from.
_ECG_LIMBS = frozenset({"LA", "RA", "LL", "RL"})


def _eog_side(token: str) -> str:
    """``LOC`` / ``ROC`` when *token* names an eye, with or without the EOG word (``EOG L``,
    ``EOG LOC``, ``E1``), or carries the EOG word and a spelled-out side in either order
    (``LEFT EOG``, ``EOG Right1``), else ``''``."""
    key = _compact(token)
    if key in _EOG_LEFT_KEYS:
        return "LOC"
    if key in _EOG_RIGHT_KEYS:
        return "ROC"
    if "EOG" in key and "LEFT" in key:
        return "LOC"
    if "EOG" in key and "RIGHT" in key:
        return "ROC"
    if key.startswith("EOG"):
        rest = key[3:]
        if rest in _EOG_LEFT_KEYS:
            return "LOC"
        if rest in _EOG_RIGHT_KEYS:
            return "ROC"
        if rest in _EOG_SIDE_WORDS:
            return _EOG_SIDE_WORDS[rest]
    return ""


def derivation_label(label: str, signal_type: str) -> str:
    """The derivation an EEG or EOG *label* records, ``C4-M1`` or ``ROC-LOC``, or ``''`` when it names none.

    For a sleep study, where channels are recorded already referenced and the scoring rules name the
    derivation: subtracting ``M1`` from a stored ``C4`` that was ``C4-M1`` subtracts it twice. Both sides
    must resolve, so a reference word (``C4-Ref``) carries nothing and names no derivation, and only
    vocabulary tokens are ever returned.
    """
    parts = _label_parts(label)
    if len(parts) != 2:
        return ""
    if signal_type == "eeg":
        primary, reference = _resolve_token(parts[0]), _resolve_token(parts[1])
    elif signal_type == "eog":
        primary, reference = _eog_side(parts[0]), _eog_side(parts[1]) or _resolve_token(parts[1])
    else:
        return ""
    return f"{primary}-{reference}" if primary and reference else ""


def _canonicalise_eog(label: str) -> str:
    """``LOC`` / ``ROC`` when a side is named, decided from the primary electrode of a
    derivation (``E1-M2``, ``EOG LOC-A2``) or a side written after a hyphen (``EOG-L``),
    else plain ``EOG``.

    E1/E2 are taken as left/right (AASM convention; a reversed montage is operator
    error, not something to second-guess here). NB: EGI high-density systems label
    EEG channels ``E1``..``EN`` — this mapping assumes clinical EOG usage.
    """
    parts = _label_parts(label)
    if not parts:
        return "EOG"
    side = _eog_side(parts[0])
    if not side and len(parts) == 2 and _compact(parts[0]) == "EOG":
        side = _EOG_SIDE_WORDS.get(_compact(parts[1]), "")
    return side or "EOG"


def _emg_site(label: str) -> str:
    """The EMG site for *label*, collapsing derivations (``Chin1-Chin2`` → Chin),
    or '' when nothing matches or the parts disagree. The hyphen of ``L-Leg`` names a side
    rather than a derivation, so the whole label is tried first, unless what follows the
    hyphen is a reference: ``Chin-Ref`` is the chin, not the chin reference."""
    parts = _label_parts(label)
    if parts and parts[-1].upper() not in _REFERENCE_SUFFIXES:
        whole = _EMG_SITE_BY_KEY.get(_compact("".join(parts)))
        if whole:
            return whole
    sites = {_EMG_SITE_BY_KEY.get(_compact(p).removeprefix("EMG").removesuffix("EMG")) for p in parts}
    sites.discard(None)
    return sites.pop() if len(sites) == 1 else ""


def _canonicalise_emg(label: str) -> str:
    """``EMG/<site>`` for a recognised site (derivations collapse to the site); a numbered
    channel keeps its number (``emg1+`` → ``EMG1``, ``EMG1-EMG2`` kept as-is), as ``ECGn``
    does; the bare word is ``EMG``, the name of a muscle channel of no known site; else
    '' — muscle-named or unmatched EMG is displayed by its raw label."""
    site = _emg_site(label)
    if site:
        return f"EMG/{site}"
    parts = _label_parts(label)
    if len(parts) == 1 and _compact(parts[0]) == "EMG":
        return "EMG"
    numbers = [re.fullmatch(r"EMG(\d+)", _compact(p)) for p in parts]
    if 1 <= len(parts) <= 2 and all(numbers):
        return "-".join(f"EMG{m.group(1)}" for m in numbers if m)
    return ""


def _ecg_core(token: str) -> str | None:
    """Reduce one side of an ECG label to what distinguishes it: ``''`` for the bare
    modality word or a limb electrode, a number, a lead name, or ``L`` / ``R`` for a
    chest side. ``None`` when *token* is not ECG-shaped."""
    key = _compact(_strip_marks(token))
    while _ECG_WORD.match(key):
        key = key[3:]
    key = key.removeprefix("LEAD")
    if not key or key in _ECG_LIMBS:
        return ""
    if key.isdigit():
        return key
    if key in _ECG_LEAD_CANON:
        return _ECG_LEAD_CANON[key]
    return _ECG_SIDES.get(key)


def _ecg_shaped(text: str) -> bool:
    """True when every part of *text* is ECG-shaped or a reference word: the test for
    whether the rest of an ``ECG``-prefixed label names the cardiac channel itself."""
    return all(_ecg_core(p) is not None or p.upper() in _REFERENCE_SUFFIXES for p in _label_parts(text))


def _canonicalise_ecg(label: str) -> str:
    """Lead name when present, numbered ``ECGn`` kept verbatim, ``ECGL`` / ``ECGR`` for a
    chest side, else generic ``ECG``.

    Numbered channels are kept because we can't know which standard position (if
    any) they map to; bipolar numbered pairs (``ECG1-ECG2``) are kept as-is. The sides
    stay distinct so a consumer can derive the bipolar trace (R - L), which carries no
    EEG reference. A pair already stored as one bipolar derivation (``ECG L-ECG R``) is
    a single trace and canonicalises to ``ECG``. A side written after a hyphen
    (``ECG-L``) is that side, not a derivation against it.
    """
    parts = _label_parts(label)
    if len(parts) == 2 and parts[1].upper() in _REFERENCE_SUFFIXES:
        parts = parts[:1]
    cores = [_ecg_core(p) for p in parts]
    if len(parts) == 1:
        core = cores[0]
    elif len(parts) == 2:
        first, second = cores
        if first == "" and second and not _ECG_WORD.match(_compact(parts[1])):
            core = second
        elif first and second and first.isdigit() and second.isdigit():
            return f"ECG{first}-ECG{second}"
        else:
            return "ECG"
    else:
        return "ECG"
    if not core:
        return "ECG"
    if core.isdigit():
        return f"ECG{core}"
    if core in ("L", "R"):
        return f"ECG{core}"
    return core


def _detect_bare_modality(label: str) -> str:
    """Modality for a label carrying no explicit EOG/EMG/EKG marker, from a small
    set of distinctive tokens, decided on the primary electrode of a derivation
    (``LOC-A2``, ``Chin1-Chin2``, ``E1-M2``). A bare ECG lead name (``II``, ``V1``) is
    cardiac: it is also the canonical form the lead is stored under, so a stored file
    reads back as what it was. Conservative — returns '' when unsure."""
    parts = _label_parts(label)
    if not parts:
        return ""
    key = _compact(parts[0])
    if key in _EOG_LEFT_KEYS or key in _EOG_RIGHT_KEYS:
        return "eog"
    if key in _EMG_BARE_KEYS or _compact("".join(parts)) in _EMG_BARE_KEYS:
        return "emg"
    if key in _ECG_LEAD_CANON:
        return "ekg"
    return ""


# --- Auxiliary role vocabulary ---------------------------------------------
# The non-electrophysiological channels a clinical recording carries alongside the
# montage, named by the rules in ``channel_rules.json``. A rule table rather than a
# label lookup because a label alone cannot always say what a channel is: ``Flow``
# is a thermal sensor or a pressure transducer, and the difference decides how an
# event on it is scored, so a rule may also ask for the unit or the transducer. Matched
# only after the modality prefix and any reference suffix are
# stripped, and only against the *entire* core: the substring matching this table
# exists to replace.
#
# Families:
#   trig — stimulus and event lines. Their samples encode *when something happened*,
#          not a biological potential, so an amplitude-based detector reading one is
#          reading a square wave (this is precisely ``EEG Photic-Ref``).
#   resp, spo2, ppg, temp, misc — real transduced measurements that are not brain,
#          eye, muscle or heart potentials, usually in their own physical units
#          (see ``processors.units``).
_CHANNEL_RULES_PATH = Path(__file__).resolve().parent / "channel_rules.json"

# The rule keys, refused at load when unknown, so a misspelt condition cannot read as a
# rule without that condition.
_RULE_KEYS = frozenset({"type", "canonical", "label", "unit", "transducer"})
_SITE_RULE_KEYS = _RULE_KEYS - {"type"}


class ChannelRuleError(ValueError):
    """A channel rule table cannot be used."""


@dataclass(frozen=True)
class ChannelRule:
    """One way of recognising a channel: the labels it answers to, and what must hold of the channel."""

    signal_type: str
    canonical: str
    labels: frozenset[str]
    units: frozenset[str] = frozenset()
    transducers: tuple[str, ...] = ()

    def matches(self, key: str, unit: str, transducer: str) -> bool:
        """Whether a channel with compacted label *key* and the given fields satisfies this rule."""
        if key not in self.labels:
            return False
        if self.units and canonical_unit(unit) not in self.units:
            return False
        return not self.transducers or any(word in transducer.lower() for word in self.transducers)


def _compact_form(label: str) -> tuple[str]:
    """What a label in a shipped or site table matches: the compacted core of a channel's label."""
    return (_compact(label),)


def _parse_rule(
    raw: object, source: str, *, types: dict[str, str] | None, label_forms: Callable[[str], Iterable[str]]
) -> ChannelRule:
    """Parse one rule. With *types*, a site rule: its type comes from the shipped name it maps to."""
    if not isinstance(raw, dict):
        raise ChannelRuleError(f"{source}: a rule must be an object.")
    unknown = sorted(set(raw) - (_RULE_KEYS if types is None else _SITE_RULE_KEYS))
    if unknown:
        raise ChannelRuleError(f"{source}: unknown rule keys {unknown}.")
    labels = raw.get("label")
    if not isinstance(labels, list) or not labels or not all(isinstance(item, str) and item for item in labels):
        raise ChannelRuleError(f"{source}: a rule needs a non-empty list of labels.")
    canonical = raw.get("canonical")
    if not isinstance(canonical, str) or not canonical:
        raise ChannelRuleError(f"{source}: a rule needs a canonical name.")
    if types is None:
        signal_type = raw.get("type")
        if signal_type not in AUXILIARY_TYPES:
            raise ChannelRuleError(f"{source}: {signal_type!r} is not an auxiliary type.")
    elif canonical in types:
        signal_type = types[canonical]
    else:
        # What keeps a site's rule from writing the site's own naming into every stored
        # file, which is the fingerprint the channel-block pass exists to remove. A registered
        # name is the one exception, and the deployment accepted it by registering.
        raise ChannelRuleError(f"{source}: {canonical!r} is not a name the platform ships or a project registered.")
    transducers = raw.get("transducer", [])
    if not isinstance(transducers, list) or not all(isinstance(item, str) and item for item in transducers):
        raise ChannelRuleError(f"{source}: transducer must be a list of words.")
    units = raw.get("unit", [])
    if not isinstance(units, list) or not all(isinstance(item, str) and item for item in units):
        raise ChannelRuleError(f"{source}: unit must be a list of units.")
    return ChannelRule(
        signal_type=signal_type,
        canonical=canonical,
        labels=frozenset(form for label in labels for form in label_forms(label)),
        units=frozenset(units),
        transducers=tuple(word.lower() for word in transducers),
    )


def parse_channel_rules(raw: object, source: str, *, site: bool = False) -> tuple[ChannelRule, ...]:
    """Parse a rule table, raising :class:`ChannelRuleError` on anything it cannot use.

    A table is an object with a ``rules`` list, tried in order. A rule names a ``canonical``
    channel and the ``label`` list it answers to, and may narrow itself with ``unit`` (canonical
    units, see ``processors.units``) and ``transducer`` (words the transducer field must contain,
    in either case). A channel missing the field a condition reads fails that condition and falls
    through to the next rule. The shipped table also gives each rule its ``type``. A *site* table
    gives none, and its ``canonical`` must be a stored name, shipped or registered
    (:func:`register_channel_names`): a site table teaches the platform new spellings, never new names.
    """
    if not isinstance(raw, dict) or not isinstance(raw.get("rules"), list):
        raise ChannelRuleError(f"{source}: a table must be an object with a rules list.")
    types = _SHIPPED_TYPES if site else None
    return tuple(_parse_rule(rule, source, types=types, label_forms=_compact_form) for rule in raw["rules"])


# Every name a channel can be stored under, with its type: the ones the modality resolvers
# above produce and the rule table's. A site table or a channel map chooses among these.
_SHIPPED_TYPES: dict[str, str] = {
    **dict.fromkeys(_TEN_TEN_ELECTRODES, "eeg"),
    **dict.fromkeys(("LOC", "ROC", "EOG"), "eog"),
    "EMG": "emg",
    **{f"EMG/{site}": "emg" for site in _EMG_SITE_BY_KEY.values()},
    **dict.fromkeys(("ECG", "ECGL", "ECGR", *_ECG_LEAD_CANON.values()), "ekg"),
}
_SHIPPED_RULES: tuple[ChannelRule, ...] = parse_channel_rules(
    json.loads(_CHANNEL_RULES_PATH.read_text(encoding="utf-8")), _CHANNEL_RULES_PATH.name
)
_SHIPPED_TYPES.update({rule.canonical: rule.signal_type for rule in _SHIPPED_RULES})

# A stored label resolves to itself whatever the file says, because the pass blanks the
# transducer and the second look at a stored file, the one the serving middleware takes on
# every de-identified download, must reproduce the first. Checked before any rule.
_SELF_RESOLVING: dict[str, tuple[str, str]] = {
    _compact(canonical): (signal_type, canonical) for canonical, signal_type in _SHIPPED_TYPES.items()
}

# The units of a trace that measures electrode contact rather than a signal.
_IMPEDANCE_UNITS = frozenset({"Ohm", "kOhm"})

# The placeholder a stored file carries for a channel with no name (``processors.edf``).
_STORED_MISC = re.compile(r"MISC_\d+")

# Numbered analogue inputs (``DC1``…``DC12``, ``AUX3``), kept individually because the
# number is the only thing identifying what was plugged in.
_NUMBERED_AUX = re.compile(r"^(DC|AUX)(\d{1,2})$")


# --- Project-registered names ------------------------------------------------
# Names a deployment's project or plugin adds to the ones the platform ships, for channels
# a device records that no shipped name fits: an electrode outside 10-10, say. A channel
# map cannot reach these, because a map chooses among stored names, and every later look
# at a stored file (serving, metadata refresh) classifies it without the map. A registered
# name is stored, so it reads back as itself the way a shipped one does.
#
# The vocabulary tables are extended in place, from ``AppConfig.ready()``, and only there: once
# the app registry is ready, workers are classifying channels, and a name added then would
# make one process store a file another process renames on the way out.

_REGISTERED_NAMES: dict[str, str] = {}

# What a registered name may look like: one token the label parser keeps whole, short
# enough to be stored with the derived-copy suffix appended.
_REGISTRABLE_NAME = re.compile(r"[A-Za-z][A-Za-z0-9_]*")
_REGISTRABLE_TYPES = frozenset({"eeg", ACC_TYPE}) | AUXILIARY_TYPES


def _registered_name_problem(name: object, signal_type: object) -> str | None:
    """Why *name* cannot be registered as *signal_type*, or ``None`` when it can."""
    if not isinstance(name, str) or not _REGISTRABLE_NAME.fullmatch(name):
        return "a name is one token of ASCII letters, digits and '_', starting with a letter"
    if signal_type not in _REGISTRABLE_TYPES:
        return f"the type must be one of {sorted(_REGISTRABLE_TYPES)}"
    if len(name) + len(DERIVED_COPY_SUFFIX) > _EDF_LABEL_WIDTH:
        return f"a stored name has to fit {_EDF_LABEL_WIDTH} bytes with {DERIVED_COPY_SUFFIX!r} appended"
    if name.lower().endswith(DERIVED_COPY_SUFFIX) or _STORED_MISC.fullmatch(name.upper()):
        return "the name has the form of a name the platform generates"
    key = _compact(name)
    if key.startswith("EEG"):
        return "a leading 'EEG' is read as the modality prefix"
    if _REGISTERED_NAMES.get(name) == signal_type:
        return None
    if key in _SELF_RESOLVING or name.upper() in _CANONICAL_BY_UPPER:
        return "the name is one the platform ships or one already registered"
    reserved = (
        _REFERENCE_SUFFIXES,
        _OLD_TO_NEW,
        _EOG_LEFT_KEYS | _EOG_RIGHT_KEYS,
        _EMG_SITE_BY_KEY,
        _ECG_LEAD_CANON,
        _EOG_SIDE_WORDS,
    )
    if any(key in words for words in reserved) or any(key in rule.labels for rule in _SHIPPED_RULES):
        return "the platform already reads the name as something else"
    # Deferred: ``edf`` imports this module at load.
    from recordings.processors.edf import extract_signal_type

    # Each later read of a stored file types the label from its text before resolving it, so a
    # name the inference or a generic prefix reads as something else would not read back.
    if extract_signal_type(name) or _GENERIC_PREFIX.match(name) or _NUMBERED_AUX.match(key):
        return "the platform reads part of the name as a modality or an input"
    return None


def register_channel_names(names: dict[str, str]) -> None:
    """Add stored channel names to the vocabulary, each with its signal type.

    Call from an ``AppConfig.ready()``. A registered ``eeg`` name resolves wherever a 10-10
    electrode does: on its own, behind the ``EEG`` prefix, with a reference stripped
    (``EEG Xy1-Ref`` → ``Xy1``) and inside a derivation (``F7-Xy1``). A channel whose primary
    electrode is a registered name is stored after the ranked electrodes, because the canonical
    order has no place for it. An auxiliary-typed name resolves as a shipped auxiliary name does.
    *names* maps each name to ``"eeg"``, ``"acc"`` or one of ``AUXILIARY_TYPES``. An ``acc`` name is an
    accelerometer axis: it is matched as an auxiliary name is, so in any case and with or without its
    separators (``Wrist_X``, ``wristx``), and two channels never store one. Site tables and channel maps
    may name a registered name as their ``canonical``. Registering a name again under the same
    type does nothing.

    Every stored, served and federated file carries the name, so registering one is the
    deployment accepting that whatever the name says about the device travels with the data.
    Each recording's de-identification record seals :func:`registered_channel_names`.

    Raises :class:`ChannelRuleError` for a name the platform could not read back as itself,
    and ``RuntimeError`` once the app registry is ready.
    """
    from django.apps import apps

    if apps.ready:
        raise RuntimeError("Channel names are registered from AppConfig.ready(), before the app registry is ready.")
    for name, signal_type in names.items():
        problem = _registered_name_problem(name, signal_type)
        if problem:
            raise ChannelRuleError(f"Cannot register channel name {name!r} as {signal_type!r}: {problem}.")
        _REGISTERED_NAMES[name] = signal_type
        _SHIPPED_TYPES[name] = signal_type
        _SELF_RESOLVING[_compact(name)] = (signal_type, name)
        if signal_type == "eeg":
            _CANONICAL_BY_UPPER[name.upper()] = name
    # A site table or map read before this registration was checked against the narrower vocabulary.
    _cached_site_tables.cache_clear()
    _read_channel_map.cache_clear()


def registered_channel_names() -> dict[str, str]:
    """The names registered in this process, with their types."""
    return dict(_REGISTERED_NAMES)


def site_rule_paths() -> list[Path]:
    """The table files ``RECORDING_CHANNEL_RULES`` names, relative paths resolved against ``BASE_DIR``.

    Empty outside a configured Django process: the module is usable on its own, and the shipped
    table answers there.
    """
    from django.conf import settings

    if not settings.configured:
        return []
    base = Path(getattr(settings, "BASE_DIR", "."))
    paths = []
    for entry in getattr(settings, "RECORDING_CHANNEL_RULES", None) or []:
        path = Path(entry)
        paths.append(path if path.is_absolute() else base / path)
    return paths


def _read_site_tables(paths: Iterable[Path]) -> tuple[tuple[ChannelRule, ...], str]:
    """The rules of the tables at *paths* and the SHA-256 of the bytes they were parsed from, ``""`` with none."""
    rules: list[ChannelRule] = []
    digest = hashlib.sha256()
    read_any = False
    for path in paths:
        try:
            content = path.read_bytes()
            raw = json.loads(content)
        except (OSError, ValueError) as error:
            raise ChannelRuleError(f"{path}: {error}") from error
        rules.extend(parse_channel_rules(raw, str(path), site=True))
        digest.update(content)
        read_any = True
    return tuple(rules), digest.hexdigest() if read_any else ""


def load_site_rules(paths: Iterable[Path]) -> tuple[ChannelRule, ...]:
    """Parse the site tables at *paths*, raising :class:`ChannelRuleError` on the first it cannot use."""
    return _read_site_tables(paths)[0]


@cache
def _cached_site_tables(key: tuple[str, ...]) -> tuple[tuple[ChannelRule, ...], str]:
    """The rules of one configuration and their digest, kept for the life of the process.

    The system check refuses a deployment whose table cannot be used, so the failure branch is
    reached only by a table edited under a running worker. It fails closed: the channels the table
    would have named become ``MISC_<n>``, and with no rules applied there is nothing to name.
    """
    try:
        return _read_site_tables(Path(entry) for entry in key)
    except ChannelRuleError as error:
        logger.error("channel rules: site table refused, its channels will not resolve: %s", error)
        return (), ""


def _site_tables() -> tuple[tuple[ChannelRule, ...], str]:
    return _cached_site_tables(tuple(str(path) for path in site_rule_paths()))


def site_rules_digest() -> str:
    """The digest of the site tables this process applies, or ``""`` with none: what the record seals.

    Taken from the same read as the rules, so a table edited under a running worker cannot be
    sealed as though it had named the channels.
    """
    return _site_tables()[1]


def _is_stored_name(label: str) -> bool:
    """Whether *label* is one a stored file carries, which the serving middleware re-reads on every download."""
    return _compact(label) in _SELF_RESOLVING or bool(_STORED_MISC.fullmatch(label.strip()))


def _active_rules() -> tuple[ChannelRule, ...]:
    """The site's rules, then the shipped ones."""
    return _site_tables()[0] + _SHIPPED_RULES


# --- Channel maps ----------------------------------------------------------
# One source's own labels, chosen when its files are ingested. A site table applies to
# everything a deployment takes in, which is no place for ``1`` or ``F``; a map applies
# only to the files it was written for.

_CHANNEL_MAP_KEY = re.compile(r"[a-z0-9][a-z0-9_-]{0,63}")


@dataclass(frozen=True)
class ChannelMap:
    """A named exact table of one source's labels, and the digest of the bytes it was parsed from."""

    key: str
    digest: str
    rules: tuple[ChannelRule, ...]

    def resolve(self, label: str, unit: str = "", transducer: str = "") -> tuple[str, str] | None:
        """The ``(signal_type, canonical_label)`` this map gives the channel, or ``None`` when it does not name it."""
        key = label.strip().casefold()
        for rule in self.rules:
            if rule.matches(key, unit, transducer):
                return rule.signal_type, rule.canonical
        return None


def _exact_form(label: str) -> tuple[str]:
    """What a label in a map matches: itself whole, in either case. One past the field could never match."""
    text = label.strip()
    if not text:
        raise ChannelRuleError(f"{label!r} is blank, which would name every unlabelled channel.")
    if len(text.encode("latin-1", "replace")) > _EDF_LABEL_WIDTH:
        raise ChannelRuleError(f"{label!r} does not fit an EDF label field, so no file can carry it.")
    return (text.casefold(),)


def parse_channel_map(raw: object, source: str, *, key: str, digest: str = "") -> ChannelMap:
    """Parse a channel map, raising :class:`ChannelRuleError` on anything it cannot use.

    The format of a site table (see :func:`parse_channel_rules`), with the same limit on names.
    Its labels are compared with the whole header label, ignoring case and nothing else: no
    prefix or reference is removed, because a map is written from the labels a source actually
    uses and a looser match reaches channels its author never saw.
    """
    if not isinstance(raw, dict) or not isinstance(raw.get("rules"), list):
        raise ChannelRuleError(f"{source}: a table must be an object with a rules list.")
    try:
        rules = tuple(_parse_rule(rule, source, types=_SHIPPED_TYPES, label_forms=_exact_form) for rule in raw["rules"])
    except ChannelRuleError as error:
        raise ChannelRuleError(f"{source}: {error}") from error
    return ChannelMap(key=key, digest=digest, rules=rules)


def channel_map_paths() -> dict[str, Path]:
    """The maps ``RECORDING_CHANNEL_MAPS`` names, by key, relative paths resolved against ``BASE_DIR``."""
    from django.conf import settings

    if not settings.configured:
        return {}
    base = Path(getattr(settings, "BASE_DIR", "."))
    paths = {}
    for key, entry in (getattr(settings, "RECORDING_CHANNEL_MAPS", None) or {}).items():
        path = Path(entry)
        paths[key] = path if path.is_absolute() else base / path
    return paths


@cache
def _read_channel_map(key: str, path: str) -> ChannelMap:
    """The map at *path*, kept for the life of the process, so the digest sealed is of what named the channels.

    A failure is raised and not cached: unlike a site table, a map was asked for by name, and a file
    ingested without it would lose its channels with no sign of why.
    """
    if not _CHANNEL_MAP_KEY.fullmatch(key):
        raise ChannelRuleError(f"{key!r} is not a channel map key: lower-case letters, digits, '-' and '_'.")
    try:
        content = Path(path).read_bytes()
        raw = json.loads(content)
    except (OSError, ValueError) as error:
        raise ChannelRuleError(f"{path}: {error}") from error
    return parse_channel_map(raw, path, key=key, digest=hashlib.sha256(content).hexdigest())


def get_channel_map(key: str) -> ChannelMap:
    """The configured map *key*, raising :class:`ChannelRuleError` when it is not configured or cannot be used."""
    path = channel_map_paths().get(key)
    if path is None:
        raise ChannelRuleError(f"No channel map {key!r} is configured.")
    return _read_channel_map(key, str(path))


def _aux_role(label: str, unit: str = "", transducer: str = "") -> tuple[str, str]:
    """Return ``(signal_type, canonical_label)`` for a recognised auxiliary channel,
    or ``('', '')``.

    Strips the ``EEG`` modality prefix and a reference suffix first, because these
    channels are routinely recorded referentially against the same reference as the
    montage (``EEG Photic-Ref``) and so arrive wearing EEG's clothes. A hyphen that is
    left is part of the name (``Resp oro-nasal``, ``Effort-THO``).
    """
    parts = _label_parts(label)
    if len(parts) == 2 and parts[1].upper() in _REFERENCE_SUFFIXES:
        parts = parts[:1]
    if not parts:
        return "", ""
    key = _compact("".join(parts))
    resolved = _SELF_RESOLVING.get(key)
    if resolved is not None:
        return resolved
    for rule in _active_rules():
        if rule.matches(key, unit, transducer):
            return rule.signal_type, rule.canonical
    numbered = _NUMBERED_AUX.match(key) if len(parts) == 1 else None
    if numbered:
        return "misc", f"{numbered.group(1)}{int(numbered.group(2))}"
    return "", ""


def classify_channel(
    label: str,
    prior_type: str = "",
    *,
    unit: str = "",
    transducer: str = "",
    channel_map: ChannelMap | None = None,
) -> tuple[str, str]:
    """Return ``(signal_type, canonical_label)`` for a raw channel *label*.

    A *channel_map* chosen for the file is consulted first and decides any label it holds,
    since an exact statement about one source outweighs every inference below. A unit of
    resistance then names an impedance trace, whatever the label says: such a trace records
    the contact of an electrode and carries that electrode's name (``E1-M2 (Imp)``). A label
    that is already a stored name is left alone, because a file an earlier pass wrote holds
    such traces as ``LOC`` or ``MISC_<n>``, and the serving middleware must not rename them.

    Otherwise dispatches per modality, conservatively:

    * **EEG** — the 10-10 vocabulary is distinctive enough to resolve a bare
      ``Fp1`` and to *upgrade an empty prior_type* to ``eeg`` (a recognised
      electrode is definitionally EEG, a stronger signal than the label-substring
      heuristic).
    * **Auxiliary** — a label whose core a rule in ``channel_rules.json`` or a site
      table names (``Photic``, ``Event``, ``Status``, ``SpO2``…), or a numbered input
      (``DC1``), takes that rule's type and canonical name. *unit* and *transducer* are
      what a rule may ask of the channel beyond its label. Checked **before** a
      substring-derived ``eeg`` prior, because that substring is exactly what mislabels
      these.
    * **Generic input prefix** — ``POL``, ``ECG`` or ``EKG`` followed by a further
      token (``POL T9``, ``ECG EOG+``, ``ECG emg1+``) names an input, not a modality:
      the rest is classified on its own, under its own inferred type, and wins when
      it resolves. Under ``ECG``/``EKG``, a rest that resolves to nothing but is
      ECG-shaped (a side, a number, a lead, a reference word) is the cardiac channel
      itself. Anything else fails closed to an unresolved channel, so an unknown
      input behind a generic prefix is never typed by the prefix word.
    * **EOG / EMG / EKG** — canonicalised when the label carries the modality word
      (via *prior_type* from ``extract_signal_type``) or is a distinctive bare
      token (``LOC``/``ROC``/``E1``/``E2``, chin/leg/arm EMG, an ECG lead name),
      decided on the primary electrode of a derivation (``E1-M2``). EOG →
      ``LOC``/``ROC``/``EOG``; EMG → ``EMG/<site>``, ``EMGn`` or ''; EKG → lead /
      ``ECGn`` / ``ECGL`` / ``ECGR`` / ``ECG``.
    * **Transducer** — a label resolving to nothing, on a channel whose *transducer* says
      ``EMG``, is ``EMG``: a muscle channel of no known site. Only this modality is read from
      the field, the one sleep exports were found to state there under local labels.
    * **Demotion** — a leftover ``eeg`` prior that resolved to no 10-10 electrode,
      matched no auxiliary role and names no eye or EMG site (``EEG LOC-Ref``,
      ``EEG Chin-Ref`` are recognised as those) is downgraded to ``misc`` with a ``''``
      canonical. It is a real channel whose modality the label does not establish,
      and ``misc`` says that; leaving it ``eeg`` would put a photic trace or a DC
      input into a detector's montage.

    A non-empty prior_type is never overridden *except* by vocabulary-backed
    decisions — promotion on a 10-10 hit, an eye or EMG site recognised behind an
    ``eeg`` prior, demotion on an ``eeg`` miss, and the rest of a generically
    prefixed label resolving (``ECG T9`` arrives with an ``ekg`` prior and is
    EEG). Anything not confidently placed returns a '' canonical
    ("unclassified") — the UI shows the raw label. Only EEG strips a reference;
    each other modality has its own collapse rule.

    Caveat, deliberately accepted: montages outside 10-10 — intracranial strips and
    depths (``RAH1``, ``LTP3``), high-density EGI (``E17``) — are demoted too when
    their label carries the ``EEG`` marker. That is the honest reading of the
    evidence available here; recognising them needs a per-recording montage
    declaration or the label-alias system the module docstring anticipates, not a
    looser substring rule.

    NB: this refines ``signal_type``, which **is** covered by the SignalInfo audit
    digest — so it applies at ingest and on reprocess (both re-bake the digest),
    never via the canonical-label backfill (which touches only the digest-excluded
    ``canonical_label``).
    """
    if channel_map is not None:
        mapped = channel_map.resolve(label, unit, transducer)
        if mapped is not None:
            return mapped

    if label.rstrip().endswith(DERIVED_COPY_SUFFIX):
        # Platform-written derived copy (see DERIVED_COPY_SUFFIX): classify the base
        # label and, when it resolves, keep the suffixed form as the canonical name so
        # the pairing convention survives re-ingest. Typed ``misc`` — a copy is not a
        # montage member and must not feed detectors or layout assessment as one.
        base = label.rstrip()[: -len(DERIVED_COPY_SUFFIX)]
        # Resolve the base under a biological-modality prior only: the copy itself is
        # typed ``misc``, and feeding that (or ``trig``) back in would short-circuit the
        # vocabulary lookup and break re-classification idempotency.
        base_prior = prior_type if prior_type.lower() in _MODALITY_PRIORS else ""
        _, base_canonical = classify_channel(base, base_prior, unit=unit, transducer=transducer)
        derived = f"{base_canonical}{DERIVED_COPY_SUFFIX}"
        # A name past the label field is cut when stored and no longer reads back as itself.
        if base_canonical and len(derived) <= _EDF_LABEL_WIDTH:
            return "misc", derived
        return "misc", ""

    if canonical_unit(unit) in _IMPEDANCE_UNITS and not _is_stored_name(label):
        return "misc", "Impedance"

    generic = _GENERIC_PREFIX.match(label)
    if generic:
        # Deferred: ``edf`` imports this module at load.
        from recordings.processors.edf import extract_signal_type

        rest = label[generic.end() :]
        rest_type, rest_canonical = classify_channel(rest, extract_signal_type(rest), unit=unit, transducer=transducer)
        if rest_canonical:
            return rest_type, rest_canonical
        if generic.group(1).lower() in ("ecg", "ekg") and _ecg_shaped(rest):
            return "ekg", _canonicalise_ecg(label)
        return ("misc", "") if rest_type == "eeg" else (rest_type, "")

    eeg = canonicalise_label(label, prior_type)
    if eeg and prior_type in ("", "eeg"):
        return "eeg", eeg

    if prior_type.lower() not in _MODALITY_PRIORS:
        aux_type, aux_canonical = _aux_role(label, unit, transducer)
        if aux_type:
            return aux_type, aux_canonical

    modality = prior_type or _detect_bare_modality(label)
    if modality == "eeg":
        modality = _detect_bare_modality(label) or modality
    if modality == "eog":
        return "eog", _canonicalise_eog(label)
    says_emg = bool(_EMG_TRANSDUCER.search(transducer))
    if modality == "emg":
        return "emg", _canonicalise_emg(label) or ("EMG" if says_emg else "")
    if modality in ("ekg", "ecg"):
        return "ekg", _canonicalise_ecg(label)
    if says_emg:
        return "emg", "EMG"
    if modality == "eeg":
        # Claimed EEG, resolved to no electrode, matched no auxiliary role.
        return "misc", ""
    return prior_type, ""


# --- Montage-shape assessment ----------------------------------------------

LAYOUT_REFERENTIAL = "referential"
LAYOUT_BIPOLAR = "bipolar"
LAYOUT_MIXED = "mixed"
LAYOUT_UNKNOWN = "unknown"


def assess_channel_layout(channels) -> tuple[str, int]:
    """Return ``(channel_layout, unresolved_channel_count)`` for a parsed channel set.

    *channels* is any iterable of objects with ``signal_type``, ``canonical_label``,
    and ``is_annotation_channel`` attributes (duck-typed; both parsed
    ``EdfSignalInfo`` objects and ``SignalInfo`` model rows qualify).

    The layout verdict is computed from the resolved EEG canonicals only —
    detection keys on the parsed structure, never on raw label strings, so
    platform-written derived copies (classified ``misc`` via
    ``DERIVED_COPY_SUFFIX``) and auxiliary channels cannot distort it:

    - ``referential`` — every resolved EEG canonical is a unique bare electrode.
    - ``bipolar`` — every resolved EEG canonical is an ``A-B`` pair.
    - ``mixed`` — bare and pair forms coexist, or a bare canonical repeats (the
      signature of a mixed-reference export: distinct references stripped from the
      same electrode).
    - ``unknown`` — no resolved EEG channels at all.

    ``unresolved_channel_count`` counts non-annotation channels with no canonical
    name — the ones the de-identification pass writes as ``MISC_<n>``; ``0`` means
    the cleaner fully normalised the recording. Both values are re-derivable from
    a cleaned file: kept-reference collision forms re-strip to duplicate bares
    (``mixed`` survives a reprocess) and ``MISC_<n>`` labels stay unresolved.
    """
    unresolved = sum(1 for c in channels if not c.is_annotation_channel and not c.canonical_label)
    eeg_canonicals = [c.canonical_label for c in channels if c.signal_type == "eeg" and c.canonical_label]
    if not eeg_canonicals:
        return LAYOUT_UNKNOWN, unresolved
    bares = [c for c in eeg_canonicals if "-" not in c]
    pairs = [c for c in eeg_canonicals if "-" in c]
    if bares and pairs:
        return LAYOUT_MIXED, unresolved
    if pairs:
        return LAYOUT_BIPOLAR, unresolved
    if len(set(bares)) < len(bares):
        return LAYOUT_MIXED, unresolved
    return LAYOUT_REFERENTIAL, unresolved


# --- Canonical channel order ------------------------------------------------

# Version of the canonical channel-order spec below. Stamped on
# ``RecordingMeta.channel_order_version`` at ingest so downstream code never has
# to guess which convention a stored file follows; bump when the ordering rules
# change. Version 2 sorts every ``MISC_<n>`` channel with the unresolved group.
# Stereo-EEG contacts were given their order (``contact_order_rank``) under version 2 without a
# bump: de-identification version 8, the first pass to store a contact, was never released with
# the earlier order.
CHANNEL_ORDER_VERSION = 2

# The fixed EEG sequence: anterior to posterior, left/right homologous pairs
# adjacent (lateral before medial, matching clinical display convention), the
# midline electrode after its row's pairs. Nz leads (nasion), Iz closes the
# scalp rows, ear/mastoid reference sites last.
CANONICAL_EEG_ORDER: tuple[str, ...] = (
    "Nz",
    "Fp1",
    "Fp2",
    "Fpz",
    "AF7",
    "AF8",
    "AF3",
    "AF4",
    "AFz",
    "F9",
    "F10",
    "F7",
    "F8",
    "F5",
    "F6",
    "F3",
    "F4",
    "F1",
    "F2",
    "Fz",
    "FT9",
    "FT10",
    "FT7",
    "FT8",
    "FC5",
    "FC6",
    "FC3",
    "FC4",
    "FC1",
    "FC2",
    "FCz",
    "T9",
    "T10",
    "T7",
    "T8",
    "C5",
    "C6",
    "C3",
    "C4",
    "C1",
    "C2",
    "Cz",
    "TP9",
    "TP10",
    "TP7",
    "TP8",
    "CP5",
    "CP6",
    "CP3",
    "CP4",
    "CP1",
    "CP2",
    "CPz",
    "P9",
    "P10",
    "P7",
    "P8",
    "P5",
    "P6",
    "P3",
    "P4",
    "P1",
    "P2",
    "Pz",
    "PO7",
    "PO8",
    "PO3",
    "PO4",
    "POz",
    "O1",
    "O2",
    "Oz",
    "Iz",
    "A1",
    "A2",
    "M1",
    "M2",
)

_EEG_ORDER_RANK: dict[str, int] = {name.upper(): i for i, name in enumerate(CANONICAL_EEG_ORDER)}

# Rank for tokens outside the vocabulary (defensive — cleaned EEG labels are
# built from it, but the sort must not blow up on unexpected input).
_UNRANKED = len(CANONICAL_EEG_ORDER)


def eeg_order_rank(label: str) -> tuple[int, int]:
    """Return the canonical-order sort key for a cleaned EEG channel label.

    Handles the three cleaned-label shapes: a bare electrode (``Fp1``), a
    bipolar pair (``Fp1-F7``), and a kept-reference form (``Fp1-A1`` /
    ``Fp1-REF``). Ranks by the primary electrode first, the suffix second, so a
    bare channel sorts immediately before its derivations and homologous pairs
    stay adjacent. Unknown tokens rank after the whole vocabulary.
    """
    primary, _, suffix = label.partition("-")
    primary_rank = _EEG_ORDER_RANK.get(_PRIME_SUFFIX.sub("", primary.strip().upper()), _UNRANKED)
    suffix_rank = _EEG_ORDER_RANK.get(_PRIME_SUFFIX.sub("", suffix.strip().upper()), _UNRANKED) if suffix else -1
    return (primary_rank, suffix_rank)


# A contact name split into its shaft and its number along the shaft.
_CONTACT_PARTS = re.compile(r"(.*?)([0-9]*)")


def _contact_rank(token: str) -> tuple[str, str, int, str]:
    shaft, number = _CONTACT_PARTS.fullmatch(token).groups()
    return (shaft.casefold(), shaft, int(number) if number else -1, token)


def contact_order_rank(label: str) -> tuple:
    """Return the canonical-order sort key for a stored stereo-EEG contact label.

    Shafts in alphabetical order, ignoring case, and along each shaft the contacts by number, so
    ``LA2`` sorts before ``LA10``. The acquisition order is not kept: it is the implant session's
    and the amplifier's, and says nothing a reader needs. A bare contact sorts before its
    derivations (``LA1``, ``LA1-LA2``), which sort by their second contact.
    """
    primary, _, suffix = label.partition("-")
    return (_contact_rank(primary), _contact_rank(suffix) if suffix else ("", "", -2, ""))


def channel_order_rank(signal_type: str, label: str) -> tuple:
    """Return the within-group sort key of a stored channel: EEG electrodes and stereo-EEG contacts are ranked.

    Every other type answers the empty key, so its group keeps the original relative order.
    """
    if signal_type == "eeg":
        return eeg_order_rank(label)
    if signal_type == "seeg":
        return contact_order_rank(label)
    return ()
