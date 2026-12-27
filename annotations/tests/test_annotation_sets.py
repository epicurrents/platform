"""The annotation-set vocabulary: a fixed list of positions, no metadata, and closed to what a file declares."""

import pytest

from annotations.annotation_sets import ANNOTATION_SET_STANDARD
from annotations.vocabularies import get_vocabulary, validate_code


def test_registered_with_display_names():
    vocabulary = get_vocabulary(ANNOTATION_SET_STANDARD)
    assert vocabulary.confined
    assert vocabulary.term_name("rater-b") == "Rater B"


@pytest.mark.parametrize("value", ["rater-a", "rater-z"])
def test_accepts_a_listed_set(value):
    assert validate_code(ANNOTATION_SET_STANDARD, value, None) == value


@pytest.mark.parametrize("value", ["", "rater-A", "rater-aa", "rater-1", "rater-a ", "Dr Smith", None, ["rater-a"]])
def test_refuses_anything_else(value):
    with pytest.raises(ValueError, match="not in the epicurrents.annotation_set"):
        validate_code(ANNOTATION_SET_STANDARD, value, None)


def test_refuses_metadata():
    with pytest.raises(ValueError, match="takes no meta"):
        validate_code(ANNOTATION_SET_STANDARD, "rater-a", {"name": "Dr Smith"})


def test_a_code_an_uploaded_file_declares_is_refused():
    from recordings.container import _accepted_code

    assert _accepted_code("epicurrents.biosignal", "BIO_TECH_TRIGGER") is not None
    assert _accepted_code(ANNOTATION_SET_STANDARD, "rater-a") is None
