"""The annotation-set vocabulary: which rater's reading of a recording an annotation belongs to.

A published dataset often ships several raters' readings of the same recordings. They are written under the system
user, so the author does not tell them apart, and a rater's name in an annotation would be text the redaction rule
withholds from a de-identified reader. The set is therefore a code: ``epicurrents.annotation_set`` with one of a fixed
list of values, which every reader is served.

A value names a position among the raters of a recording and never a person: ``rater-a`` on the recordings of one
dataset and on those of another are unrelated. The list is enumerated rather than a pattern so that a value has no room
for anything but the position.

A set on a recording is a ``Label`` carrying the set's code, and its events carry the same code beside the one that
names their finding. The label is written for an empty set too, which tells a recording a rater found nothing in from
one the rater did not read. ``library.annotation_set_import`` writes them.
"""

from __future__ import annotations

from string import ascii_lowercase
from typing import Any

from annotations.vocabularies import register_vocabulary

ANNOTATION_SET_STANDARD = "epicurrents.annotation_set"

#: The accepted values and their display names.
ANNOTATION_SETS: dict[str, str] = {f"rater-{letter}": f"Rater {letter.upper()}" for letter in ascii_lowercase}


def _validate(value: Any, meta: Any) -> None:
    """Accept only a listed set, and no ``meta``: a rater's particulars would be personal data nothing here needs."""
    if not isinstance(value, str) or value not in ANNOTATION_SETS:
        raise ValueError(f"term {value!r} is not in the {ANNOTATION_SET_STANDARD} vocabulary")
    if meta is not None:
        raise ValueError(f"a code of {ANNOTATION_SET_STANDARD} takes no meta")


def register_annotation_set_vocabulary() -> None:
    """Register the vocabulary; called from ``AnnotationsConfig.ready()``.

    Registered as ``confined`` although its values are enumerated: ``closed`` is what lets ingest accept a code a file
    declares, and an uploaded file must not be able to put a rater's set on its recording.
    """
    register_vocabulary(
        ANNOTATION_SET_STANDARD,
        label="Epicurrents annotation sets",
        version="1.0",
        validator=_validate,
        term_name=ANNOTATION_SETS.get,
        confined=True,
    )
