"""Header-derived DICOM values stay out of the audit trail (0b-05, 5d-05).

Demographics were masked with an unsalted digest a guess recovers; dates, times, descriptions and UIDs were written in
the clear, and with de-identification off they are the source's own. All are withheld as a constant now.
"""

from activity.audit import _MASKED_FIELDS, _WITHHELD_FIELDS

WITHHELD = {
    "dicom.dicomstudy": {
        "patient_name",
        "patient_id",
        "patient_birth_date",
        "patient_sex",
        "patient_age",
        "accession_number",
        "study_instance_uid",
        "study_date",
        "study_time",
        "study_description",
    },
    "dicom.dicomseries": {"series_instance_uid", "series_description", "series_date"},
    "dicom.dicominstance": {"sop_instance_uid", "frame_of_reference_uid", "source_hash"},
}


def test_header_values_are_withheld_not_masked():
    for label, fields in WITHHELD.items():
        assert fields <= _WITHHELD_FIELDS.get(label, frozenset()), label
        assert not fields & _MASKED_FIELDS.get(label, frozenset()), label
