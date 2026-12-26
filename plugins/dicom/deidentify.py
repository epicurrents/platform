"""DICOM header de-identification at ingest: the PS3.15 Annex E basic profile with the platform's dummies.

⚠️ LOAD-BEARING — the stored file is what every serving surface returns. The study list, the study detail, the
OHIF JSON, DICOMweb, WADO-URI, sharing and attachment inheritance all read the stored rows and files, so this pass
is the only thing between an uploaded study's identifying tags and every grantee, share-token holder and reader of
an attached recording. A dropped action, a nested sequence the walk skips, a UID left as uploaded or a dummy that
reads as a real value serves the patient's identity to all of them with every surface's own tests still green. The
contract test is ``plugins/dicom/tests/test_deidentify.py``; ``DICOM_DEIDENTIFICATION_VERSION`` is pinned there to a
digest of this module's definitions, of the Annex E table it applies, of the upload gate's allowlist in
``ingest.py`` and of the encoding check in ``encoding.py``, so a behaviour change without a version bump fails
the suite. Never re-pin an existing version: studies stamped with it were written by the old code.

The tag table is the one dicom-anonymizer ships for the 2026c edition of the standard (``ANNEX_E_TABLE``). Its
action functions are not used. They apply the table to the top level of a dataset only, so an identifying attribute
inside a sequence survives; they write ``ANONYMIZED`` as their dummy, which the platform never displays (see
``docs/anonymisation-compliance.md``); and they replace UIDs with random values cached per process, which splits a
study uploaded in several requests into several studies.

What the pass does, wherever an attribute appears, top level or nested:

- **Annex E actions.** D writes a dummy, Z a zero-length value, X removes, U replaces a UID. A composite code resolves
  to the form that keeps the dataset valid without knowing the IOD: Z/D, X/D and X/Z/D to D, X/Z to Z, and X/Z/U* (a
  referencing sequence) to the sequence with its UIDs replaced.
  U on an element that is not a UID by VR replaces its string values the same way, and refuses the file when the
  value is not a string, so a UID declared under another VR is never kept as uploaded.
- **Attributes the table does not list.** A public attribute with no action is decided by its VR, the dictionary's
  where the file declares another: a UID is replaced unless its tag names a class, a transfer syntax, a coding
  scheme, a context group or a mapping resource (``KEPT_UID_TAGS``) or its value is one the standard registers;
  a person name and free text (LT, ST, UT, UC, UR) are emptied, and so is a short or long string (SH, LO) outside the
  reviewed ``KEPT_SHORT_TEXT``; a date or time takes the dummy; an attribute the dictionary does not know, or one of
  VR UN, is removed, as is a sequence declared as something else. A tag named here keeps its value only under its own
  VR. Coded strings (CS), numbers and pixel data are
  kept, which is what leaves the image and its geometry readable.
- **Dummies.** ``X`` for text, the recording pass's fixed date ``19850101`` and a midnight time for every date and
  time, ``0`` for numbers. Dates are dummied for Z as well as D, so no date of the source survives in any form.
- **UIDs.** ``2.25.`` followed by the decimal of the first 128 bits of HMAC-SHA256 over the source UID (PS3.5 B.2),
  under a key of the uploading author's own: ``HMAC-SHA256(DICOM_UID_KEY, "epicurrents.dicom.uid.author:<pk>")``,
  the author's primary key in decimal (:func:`author_uid_key`). Deriving a key per author, rather than hashing the
  author and the UID together, leaves no encoding in which one author's input reads as another's. Deterministic
  across requests, workers and restarts for one author, so a study that author uploads in several batches converges
  on one study and a reference inside it still names its target. Unrelated between authors: an account that uploads
  a file carrying a guessed source UID reads back its own replacement, which says nothing about the one on a study
  another author shared with it, and two authors' copies of one examination carry no equal UID. What remains is the
  author's own: the same author uploading a source UID again gets the same replacement, which is what convergence
  needs. The primary key is never written anywhere by the pass.
- **Kept.** Study and series descriptions (``KEPT``), against the profile's X: ingest runs them through the text
  hygiene check instead. With ``retain_patient_characteristics``, the attributes in ``PATIENT_CHARACTERISTICS``.
  Either is emptied where the file declares it under a VR other than its own.
- **Removed.** Every private attribute, private creators included, and the 128-byte preamble, which a dual-format
  file uses for a header of its own.
- **Marked.** De-identification Method naming this version, the Annex E codes of what was applied to the header, and
  Longitudinal Temporal Information Modified ``REMOVED``, so a file that leaves the platform says what was done to
  it. Patient Identity Removed is ``NO`` on every file from version 2: the pass is a best-effort failsafe over the
  header attributes that reads no pixel, and no surface describes a stored study as de-identified (the owner's
  ruling on 5d-01). Version 1 wrote ``YES`` for a file the upload gate's acquisition allowlist passed; such a file
  keeps that stamp until it is uploaded again. PS3.3 C.7.1.1 lets the method attributes be present with ``NO``.

A file whose elements are not all in one VR encoding, or whose headers do not fit the file, is refused before it is
read (``encoding.py``): pydicom would take one attribute into the value of another, out of this pass's reach.

The file meta header is rebuilt from the class, the new instance UID and the transfer syntax, which drops the source
application entity titles and any private information it carried. Pixel data is untouched: text burned into the
image is not a header attribute, and the upload gate asks the author to confirm it is absent for every file outside
its allowlist (``ingest.py``).
"""

import hashlib
import hmac
import struct

from dicomanonymizer.dicomfields_selector import dicom_anonymization_database_selector
from pydicom import DataElement, Dataset, Sequence
from pydicom.charset import convert_encodings
from pydicom.datadict import DicomDictionary
from pydicom.dataset import FileMetaDataset
from pydicom.filereader import _is_implicit_vr, _read_command_set_elements, data_element_generator, read_partial
from pydicom.filewriter import correct_ambiguous_vr_element
from pydicom.multival import MultiValue
from pydicom.tag import Tag
from pydicom.uid import UID, DeflatedExplicitVRLittleEndian

from plugins.dicom.encoding import check_encoding
from plugins.dicom.reading import FileSlice, HeaderReader, checked_transfer_syntax

#: Bumped with every change to what the pass writes. Stamped on each instance it rewrites. Version 2 stamps Patient
#: Identity Removed ``NO`` on every file and names the pass a best-effort header pass in De-identification Method.
#: Version 3 copies the pixel data from file to file without holding it; what it writes is what 2 wrote.
#: Version 4 refuses a file that mixes VR encodings (``encoding.py``) and writes what 3 wrote for every other.
#: Version 5 keeps a short or long string the table does not list only if ``KEPT_SHORT_TEXT`` names it, removes a
#: sequence declared as something else, empties any other attribute declared as bytes, and keeps an attribute by its tag
#: only where the file declares it under its own VR.
DICOM_DEIDENTIFICATION_VERSION = 5

#: The pixel data attributes, and the VR each has in an implicit VR file, which states none.
_PIXEL_DATA = {0x7FE00008: "OF", 0x7FE00009: "OD", 0x7FE00010: "OB or OW"}
_UNDEFINED_LENGTH = 0xFFFFFFFF
_SPECIFIC_CHARACTER_SET = 0x00080005

#: The dicom-anonymizer database module holding the Annex E table, named by the standard's edition.
ANNEX_E_TABLE = "dicomfields_2026c"

DUMMY_TEXT = "X"
DUMMY_DATE = "19850101"
DUMMY_TIME = "000000"
DUMMY_DATETIME = "19850101000000"

#: Kept although the profile removes them: the study and series descriptions, decision 4 of the plan.
KEPT = frozenset({Tag(0x0008, 0x1030), Tag(0x0008, 0x103E)})

#: Kept when the deployment retains patient characteristics: sex, age, size and weight.
PATIENT_CHARACTERISTICS = frozenset(
    {Tag(0x0010, 0x0040), Tag(0x0010, 0x1010), Tag(0x0010, 0x1020), Tag(0x0010, 0x1030)}
)

_CATEGORY_ACTIONS = {
    "D_TAGS": "D",
    "Z_TAGS": "Z",
    "X_TAGS": "X",
    "U_TAGS": "U",
    "Z_D_TAGS": "D",
    "X_Z_TAGS": "Z",
    "X_D_TAGS": "D",
    "X_Z_D_TAGS": "D",
    "X_Z_U_STAR_TAGS": "U*",
}

_TEXT_VRS = frozenset({"AE", "CS", "LO", "LT", "PN", "SH", "ST", "UC", "UR", "UT"})
_BINARY_NUMBER_VRS = frozenset({"FD", "FL", "SL", "SS", "SV", "UL", "US", "UV", "AT"})
_BYTES_VRS = frozenset({"OB", "OD", "OF", "OL", "OV", "OW", "UN"})
_DATE_DUMMIES = {"DA": DUMMY_DATE, "TM": DUMMY_TIME, "DT": DUMMY_DATETIME}
_FREE_TEXT_VRS = frozenset({"LT", "ST", "UT", "UC", "UR"})
_SHORT_TEXT_VRS = frozenset({"LO", "SH"})
#: The VRs the fallback acts on when the table is silent; every other VR is kept.
_FALLBACK_VRS = frozenset({"UI", "PN", "UN"}) | _FREE_TEXT_VRS | _SHORT_TEXT_VRS | frozenset(_DATE_DUMMIES)

#: UID attributes the table does not list and the fallback keeps as uploaded: each names a SOP class, a transfer
#: syntax, a coding scheme, a context group or a mapping resource, never an instance, study, series, device or
#: event. Every other unlisted UID is replaced unless its value is registered by the standard.
KEPT_UID_TAGS = frozenset(
    {
        Tag(0x0004, 0x1510),  # Referenced SOP Class UID in File
        Tag(0x0004, 0x1512),  # Referenced Transfer Syntax UID in File
        Tag(0x0004, 0x151A),  # Referenced Related General SOP Class UID in File
        Tag(0x0008, 0x0016),  # SOP Class UID
        Tag(0x0008, 0x001A),  # Related General SOP Class UID
        Tag(0x0008, 0x001B),  # Original Specialized SOP Class UID
        Tag(0x0008, 0x0062),  # SOP Classes in Study
        Tag(0x0008, 0x010C),  # Coding Scheme UID
        Tag(0x0008, 0x0117),  # Context UID
        Tag(0x0008, 0x0118),  # Mapping Resource UID
        Tag(0x0008, 0x040E),  # Stored Instance Transfer Syntax UID
        Tag(0x0008, 0x1150),  # Referenced SOP Class UID
        Tag(0x0008, 0x115A),  # SOP Classes Supported
        Tag(0x0008, 0x3002),  # Available Transfer Syntax UID
        Tag(0x0034, 0x0003),  # Flow Transfer Syntax UID
        Tag(0x0400, 0x0010),  # MAC Calculation Transfer Syntax UID
        Tag(0x0400, 0x0510),  # Encrypted Content Transfer Syntax UID
        Tag(0x3010, 0x0052),  # Pertinent SOP Classes in Study
        Tag(0x3010, 0x0053),  # Pertinent SOP Classes in Series
    }
)

#: The short and long strings (LO, SH) the table does not list and the pass keeps as uploaded, reviewed one by one: what
#: a reader needs to make sense of the image, and what a machine rather than a person writes. Every other one is
#: emptied, which is where the notes, contacts, device and booking identifiers and calendar dates of these VRs are.
#: A name somebody typed into a kept attribute, a code's meaning or a segment's label, stays: the pass reads no value.
KEPT_SHORT_TEXT = frozenset(
    {
        # Coding: the code, its scheme and its meaning, which a structured report and a segment are read by.
        Tag(0x0008, 0x0101),  # Extended Code Value
        Tag(0x0008, 0x0100),  # Code Value
        Tag(0x0008, 0x0102),  # Coding Scheme Designator
        Tag(0x0008, 0x0103),  # Coding Scheme Version
        Tag(0x0008, 0x0104),  # Code Meaning
        Tag(0x0008, 0x0112),  # Coding Scheme Registry
        Tag(0x0008, 0x0122),  # Mapping Resource Name
        # The equipment and software that made the object.
        Tag(0x0008, 0x0070),  # Manufacturer
        Tag(0x0008, 0x1090),  # Manufacturer's Model Name
        Tag(0x0008, 0x0222),  # Manufacturer's Related Model Group
        Tag(0x0018, 0x1020),  # Software Versions
        Tag(0x0018, 0x1016),  # Secondary Capture Device Manufacturer
        Tag(0x0018, 0x1018),  # Secondary Capture Device Manufacturer's Model Name
        Tag(0x0018, 0x1019),  # Secondary Capture Device Software Versions
        Tag(0x0018, 0x1017),  # Hardcopy Device Manufacturer
        Tag(0x0018, 0x101A),  # Hardcopy Device Software Version
        Tag(0x0018, 0x101B),  # Hardcopy Device Manufacturer's Model Name
        Tag(0x0018, 0x1023),  # Digital Image Format Acquired
        Tag(0x0018, 0x1022),  # Video Image Format Acquired
        Tag(0x0018, 0x702A),  # Detector Manufacturer Name
        Tag(0x0018, 0x702B),  # Detector Manufacturer's Model Name
        Tag(0x0018, 0x9041),  # Receive Coil Manufacturer Name
        Tag(0x0018, 0x9050),  # Transmit Coil Manufacturer Name
        Tag(0x0018, 0x9524),  # Application Name
        Tag(0x0018, 0x9525),  # Application Version
        Tag(0x0018, 0x9526),  # Application Manufacturer
        Tag(0x0020, 0x3404),  # Modifying Device Manufacturer
        Tag(0x3010, 0x001A),  # Manufacturer's Model Version
        # How the image was acquired and reconstructed.
        Tag(0x0008, 0x2120),  # Stage Name
        Tag(0x0008, 0x2127),  # View Name
        Tag(0x0008, 0x2132),  # Event Timer Name(s)
        Tag(0x0018, 0x0024),  # Sequence Name
        Tag(0x0018, 0x9005),  # Pulse Sequence Name
        Tag(0x0018, 0x0030),  # Radionuclide
        Tag(0x0018, 0x0031),  # Radiopharmaceutical
        Tag(0x0018, 0x1070),  # Radiopharmaceutical Route
        Tag(0x0018, 0x0034),  # Intervention Drug Name
        Tag(0x0018, 0x1040),  # Contrast/Bolus Route
        Tag(0x0018, 0x0085),  # Imaged Nucleus
        Tag(0x0018, 0x1061),  # Trigger Source or Type
        Tag(0x0018, 0x1064),  # Cardiac Framing Type
        Tag(0x0018, 0x1085),  # PVC Rejection
        Tag(0x0018, 0x1160),  # Filter Type
        Tag(0x0018, 0x1161),  # Type of Filters
        Tag(0x0018, 0x1180),  # Collimator/grid Name
        Tag(0x0018, 0x11A4),  # Paddle Description
        Tag(0x0018, 0x11B0),  # Acquisition Mode
        Tag(0x0018, 0x11B1),  # Dose Mode Name
        Tag(0x0018, 0x1210),  # Convolution Kernel
        Tag(0x0018, 0x1250),  # Receive Coil Name
        Tag(0x0018, 0x1251),  # Transmit Coil Name
        Tag(0x0018, 0x1260),  # Plate Type
        Tag(0x0018, 0x1261),  # Phosphor Type
        Tag(0x0018, 0x1401),  # Acquisition Device Processing Code
        Tag(0x0018, 0x5000),  # Output Power
        Tag(0x0018, 0x5010),  # Transducer Data
        Tag(0x0018, 0x5020),  # Processing Function
        Tag(0x0018, 0x5021),  # Postprocessing Function
        Tag(0x0018, 0x9046),  # Multi-Coil Configuration
        Tag(0x0018, 0x9047),  # Multi-Coil Element Name
        Tag(0x0018, 0x9175),  # Applicable Safety Standard Description
        Tag(0x0018, 0x9252),  # ASL Technique Description
        Tag(0x0018, 0x925B),  # ASL Crusher Description
        Tag(0x0018, 0x925E),  # ASL Bolus Cut-off Technique
        Tag(0x0018, 0x9320),  # Image Filter
        Tag(0x0018, 0x9433),  # Field of View Description
        Tag(0x0018, 0x9528),  # Algorithm Description
        Tag(0x0018, 0x9531),  # Reconstruction Description
        Tag(0x0054, 0x0018),  # Energy Window Name
        Tag(0x0054, 0x1101),  # Attenuation Correction Method
        Tag(0x0054, 0x1103),  # Reconstruction Method
        Tag(0x0054, 0x1104),  # Detector Lines of Response Used
        Tag(0x0054, 0x1105),  # Scatter Correction Method
        Tag(0x0048, 0x0106),  # Optical Path Identifier
        Tag(0x006A, 0x000E),  # Referenced Optical Path Identifier
        Tag(0x300A, 0x0226),  # Source Isotope Name
        Tag(0x3010, 0x0005),  # Effective Dose Calculation Method Description
        # Position, dimensions and frames.
        Tag(0x0020, 0x1020),  # Reference
        Tag(0x0020, 0x103F),  # Target Position Reference Indicator
        Tag(0x0020, 0x1040),  # Position Reference Indicator
        Tag(0x0020, 0x9056),  # Stack ID
        Tag(0x0020, 0x9213),  # Dimension Index Private Creator
        Tag(0x0020, 0x9238),  # Functional Group Private Creator
        Tag(0x0020, 0x9421),  # Dimension Description Label
        Tag(0x0020, 0x9453),  # Frame Label
        Tag(0x0018, 0x2002),  # Frame Label Vector
        Tag(0x0018, 0x2006),  # Display Window Label Vector
        Tag(0x0070, 0x0310),  # Fiducial Identifier
        # What a stored value means and how it is shown.
        Tag(0x0028, 0x0A04),  # Pixel Spacing Calibration Description
        Tag(0x0028, 0x1054),  # Rescale Type
        Tag(0x0028, 0x1055),  # Window Center & Width Explanation
        Tag(0x0028, 0x3003),  # LUT Explanation
        Tag(0x0028, 0x3004),  # Modality LUT Type
        Tag(0x0040, 0x9210),  # LUT Label
        Tag(0x0022, 0x1454),  # Pixel Value Mapping Explanation
        Tag(0x0060, 0x3010),  # Histogram Explanation
        Tag(0x0070, 0x0227),  # Font Name
        Tag(0x0070, 0x0229),  # CSS Font Name
        Tag(0x0042, 0x0012),  # MIME Type of Encapsulated Document
        Tag(0x0042, 0x0014),  # List of MIME Types
        # Segments and surfaces. Electrode contacts are matched to segments by the segment's label.
        Tag(0x0062, 0x0005),  # Segment Label
        Tag(0x0062, 0x0009),  # Segment Algorithm Name
        Tag(0x0066, 0x000B),  # Surface Processing Description
        Tag(0x0066, 0x0031),  # Algorithm Version
        Tag(0x0066, 0x0036),  # Algorithm Name
        Tag(0x0066, 0x0106),  # Track Set Label
    }
)

#: Domain separation for the per-author UID key, so the derivation shares no input with any other use of the key.
_AUTHOR_KEY_LABEL = b"epicurrents.dicom.uid.author:"

_BASIC_PROFILE = ("113100", "Basic Application Confidentiality Profile")
_RETAIN_CHARACTERISTICS = ("113108", "Retain Patient Characteristics Option")


class DeidentificationError(ValueError):
    """Raised for an attribute the pass cannot de-identify; the file is refused rather than stored as uploaded."""


def _load_table() -> tuple[dict[int, str], list[tuple[int, int, int, int, str]]]:
    """Return the Annex E table as exact tag → action, plus the masked repeating-group entries."""
    database = dicom_anonymization_database_selector(ANNEX_E_TABLE)
    exact: dict[int, str] = {}
    masked: list[tuple[int, int, int, int, str]] = []
    for category, action in _CATEGORY_ACTIONS.items():
        for entry in database[category]:
            if len(entry) == 4:
                masked.append((*entry, action))
            else:
                exact[Tag(*entry)] = action
    return exact, masked


_EXACT_ACTIONS, _MASKED_ACTIONS = _load_table()


def _action_for(tag: int, retain_patient_characteristics: bool) -> str | None:
    """Return the action for *tag*: an Annex E code, ``K`` for a kept attribute, or None when the table is silent."""
    if tag in KEPT or (retain_patient_characteristics and tag in PATIENT_CHARACTERISTICS):
        return "K"
    action = _EXACT_ACTIONS.get(tag)
    if action is not None:
        return action
    group, element = tag >> 16, tag & 0xFFFF
    for g, e, group_mask, element_mask, masked_action in _MASKED_ACTIONS:
        if group & group_mask == g & group_mask and element & element_mask == e & element_mask:
            return masked_action
    return None


def author_uid_key(key: str, author_id: int) -> bytes:
    """Return the UID key of the author with primary key *author_id*, derived from ``DICOM_UID_KEY``.

    Raises :class:`DeidentificationError` for an empty key or an *author_id* that is not an integer, so no file is
    ever rewritten under a key shared between authors.
    """
    if not key:
        raise DeidentificationError("DICOM_UID_KEY is not set.")
    if isinstance(author_id, bool) or not isinstance(author_id, int):
        raise DeidentificationError("UID replacement needs the uploading author's primary key.")
    return hmac.new(key.encode(), _AUTHOR_KEY_LABEL + str(author_id).encode(), hashlib.sha256).digest()


def _replacement_uid(uid: str, uid_key: bytes) -> str:
    """Return the replacement for *uid* under an author's *uid_key*: ``2.25.`` and 128 bits of HMAC-SHA256."""
    source = "".join(str(uid).replace("\x00", "").split())
    digest = hmac.new(uid_key, source.encode(), hashlib.sha256).digest()
    return f"2.25.{int.from_bytes(digest[:16], 'big')}"


def hash_uid(uid: str, key: str, author_id: int) -> str:
    """Return the replacement for *uid* as uploaded by the author *author_id*, at most 44 characters.

    *key* is ``DICOM_UID_KEY``. The same UID gives the same result for one author and unrelated results for two.
    """
    return _replacement_uid(uid, author_uid_key(key, author_id))


def _is_registered_uid(value: str) -> bool:
    """Return True for a UID the standard itself registers: a SOP class, a transfer syntax, a well-known frame."""
    uid = UID("".join(str(value).replace("\x00", "").split()))
    return not uid.is_private and uid.name != uid


def _replace_uids(element, key: bytes, *, keep_registered: bool = False) -> None:
    """Replace every UID *element* holds, whatever VR the file declares for it.

    Raises :class:`DeidentificationError` for a value that is not a string, which cannot be a UID and would
    otherwise be kept as uploaded. With *keep_registered*, a value the standard registers is left as it is.
    """
    value = element.value
    values = list(value) if isinstance(value, (MultiValue, list, tuple)) else [value]
    values = [v for v in values if v is not None and v != ""]
    if not values:
        return
    if not all(isinstance(v, str) for v in values):
        raise DeidentificationError(f"Cannot replace the UID at {element.tag}: VR {element.VR} holds no string.")
    replaced = [v if keep_registered and _is_registered_uid(v) else _replacement_uid(v, key) for v in values]
    element.value = replaced if len(replaced) > 1 else replaced[0]


def _dummy(ds: Dataset, element, key: bytes) -> None:
    """D: replace *element* with a non-zero-length dummy consistent with its VR."""
    vr = element.VR
    if vr == "SQ":
        for item in element.value:
            for tag in list(item.keys()):
                if tag.is_private:
                    del item[tag]
                else:
                    _dummy(item, item[tag], key)
    elif vr == "UI":
        _replace_uids(element, key)
    elif vr in _DATE_DUMMIES:
        element.value = _DATE_DUMMIES[vr]
    elif vr in _TEXT_VRS:
        element.value = DUMMY_TEXT
    elif vr == "AS":
        element.value = "000Y"
    elif vr in ("DS", "IS"):
        element.value = "0"
    elif vr in _BINARY_NUMBER_VRS:
        element.value = 0
    elif vr in _BYTES_VRS:
        element.value = b"\x00" * 8
    else:
        raise DeidentificationError(f"No dummy for VR {vr} at {element.tag}.")


def _empty(ds: Dataset, element) -> None:
    """Z: replace *element* with a zero-length value; a date or time takes the dummy instead."""
    vr = element.VR
    if vr == "SQ":
        element.value = Sequence()
    elif vr in _DATE_DUMMIES:
        element.value = _DATE_DUMMIES[vr]
    elif vr in _BYTES_VRS:
        element.value = b""
    elif vr in _BINARY_NUMBER_VRS:
        element.value = None
    else:
        element.value = ""


def _has_its_vr(element) -> bool:
    """Whether the file declares *element* under the VR the dictionary gives it, a short and a long string being alike.

    An attribute kept by its tag was reviewed as what the dictionary says it holds. Under another VR it can be text of
    any length, or bytes nothing here can read.
    """
    expected = DicomDictionary[element.tag][0]
    return element.VR == expected or (element.VR in _SHORT_TEXT_VRS and expected in _SHORT_TEXT_VRS)


def _walk(ds: Dataset, key: bytes, retain_patient_characteristics: bool) -> None:
    """Apply the table to every attribute of *ds* and, recursively, of every sequence item it holds.

    *key* is the author's UID key here and in every helper it calls, never ``DICOM_UID_KEY`` itself.

    An attribute the table is silent on is removed when the dictionary does not know it or its VR is UN, and is
    otherwise decided by :func:`_fallback`.
    """
    for tag in list(ds.keys()):
        if tag.is_private:
            del ds[tag]
            continue
        element = ds[tag]
        action = _action_for(tag, retain_patient_characteristics)
        if action == "X":
            del ds[tag]
        elif action == "Z" or (action == "K" and not _has_its_vr(element)):
            _empty(ds, element)
        elif action == "D":
            _dummy(ds, element, key)
        elif (action == "U" and element.VR != "SQ") or (action == "U*" and element.VR == "UI"):
            _replace_uids(element, key)
        elif action == "U*" and element.VR != "SQ":
            _empty(ds, element)
        elif action is None and (tag not in DicomDictionary or element.VR == "UN"):
            del ds[tag]
        elif element.VR == "SQ":
            # U* on a sequence, or no rule: keep the sequence and clean what it holds.
            for item in element.value:
                _walk(item, key, retain_patient_characteristics)
        elif action is None:
            _fallback(ds, element, key)


def _fallback(ds: Dataset, element, key: bytes) -> None:
    """Decide a dictionary attribute the table has no action for by its VR, so an unlisted identifier is not kept.

    The dictionary's VR decides where the file declares another, so an explicit-VR file cannot keep a person name
    by calling it a long string. An attribute kept by its tag is kept only under its own VR. A sequence declared under another VR is removed, and any other attribute declared as
    bytes is emptied, since nothing here can read what such a value holds.
    """
    declared = DicomDictionary[element.tag][0]
    if declared == "SQ":
        del ds[element.tag]
        return
    vr = declared if declared in _FALLBACK_VRS else element.VR
    if vr == "UI":
        if element.tag not in KEPT_UID_TAGS or not _has_its_vr(element):
            _replace_uids(element, key, keep_registered=True)
    elif vr == "PN" or vr in _FREE_TEXT_VRS:
        _empty(ds, element)
    elif vr in _DATE_DUMMIES:
        element.value = _DATE_DUMMIES[vr]
    elif vr in _SHORT_TEXT_VRS:
        if element.tag not in KEPT_SHORT_TEXT or not _has_its_vr(element):
            _empty(ds, element)
    elif vr in _BYTES_VRS and _BYTES_VRS.isdisjoint(declared.split(" or ")):
        _empty(ds, element)


def _mark(ds: Dataset, retain_patient_characteristics: bool) -> None:
    """Write the attributes that say what was done to the dataset (PS3.15 E.1.1, PS3.3 C.7.1.1).

    Patient Identity Removed is ``NO`` on every file, overwriting a value the source carried: the pass is a
    best-effort failsafe over the header attributes, which keeps coded strings and reviewed labels and reads no pixel,
    so the platform does not state that a file's identity was removed (the owner's ruling on finding 5d-01). The
    method, its codes and the temporal marking describe what the header pass did.
    """
    ds.PatientIdentityRemoved = "NO"
    ds.LongitudinalTemporalInformationModified = "REMOVED"
    method = [
        f"Epicurrents DICOM pass {DICOM_DEIDENTIFICATION_VERSION}",
        "Header attributes processed, best effort",
        "PS3.15 Annex E 2026c",
        "Descriptions kept",
    ]
    codes = [_BASIC_PROFILE]
    if retain_patient_characteristics:
        method.append("Patient characteristics kept")
        codes.append(_RETAIN_CHARACTERISTICS)
    ds.DeidentificationMethod = method
    items = []
    for value, meaning in codes:
        item = Dataset()
        item.CodeValue = value
        item.CodingSchemeDesignator = "DCM"
        item.CodeMeaning = meaning
        items.append(item)
    ds.DeidentificationMethodCodeSequence = Sequence(items)


def deidentify_dataset(
    ds: Dataset,
    *,
    key: str,
    author_id: int,
    retain_patient_characteristics: bool = False,
) -> Dataset:
    """De-identify *ds* in place and return it.

    *key* is ``DICOM_UID_KEY``, which must not be empty, and *author_id* the primary key of the user the file is
    stored for: UIDs are replaced under that author's key. Patient Identity Removed is ``NO`` on every file from
    version 2, whatever the caller knows of the pixels, which ``DicomInstance.pixel_review`` records; version 1 took an
    ``identity_removed`` argument for the stamp, removed with it.
    """
    uid_key = author_uid_key(key, author_id)
    _walk(ds, uid_key, retain_patient_characteristics)
    _mark(ds, retain_patient_characteristics)
    source_meta = getattr(ds, "file_meta", None)
    meta = FileMetaDataset()
    meta.MediaStorageSOPClassUID = ds.SOPClassUID
    meta.MediaStorageSOPInstanceUID = ds.SOPInstanceUID
    meta.TransferSyntaxUID = source_meta.TransferSyntaxUID
    ds.file_meta = meta
    ds.preamble = b"\x00" * 128
    return ds


def _at_pixel_data(tag, vr, length) -> bool:
    return tag in _PIXEL_DATA


def _encapsulated_length(reader: HeaderReader) -> int:
    """The bytes of the items from *reader*'s position up to their delimiter, which it is left behind."""
    start = reader.tell()
    while True:
        head = reader.read_uncounted(8)
        if head[:4] == b"\xfe\xff\xdd\xe0":  # Sequence Delimitation Item
            return reader.tell() - len(head) - start
        if len(head) < 8:
            raise DeidentificationError("The compressed pixel data has no end.")
        tag, length = head[:4], struct.unpack("<L", head[4:])[0]
        if tag != b"\xfe\xff\x00\xe0" or length == _UNDEFINED_LENGTH:  # Item
            raise DeidentificationError("The compressed pixel data is not a sequence of items.")
        reader.seek(length, 1)


def _read_pixel_element(reader: HeaderReader, *, implicit: bool, little_endian: bool) -> DataElement | None:
    """The pixel data element at *reader*'s position, its value left in the file; None where no such element is."""
    order = "<" if little_endian else ">"
    head = reader.read(8)
    if len(head) < 8:
        return None
    group, element = struct.unpack(f"{order}HH", head[:4])
    tag = Tag(group, element)
    if tag not in _PIXEL_DATA:
        return None
    if implicit:
        vr = _PIXEL_DATA[tag]
        length = struct.unpack(f"{order}L", head[4:])[0]
    else:
        vr = head[4:6].decode("latin-1")
        if vr == "UN":
            vr = _PIXEL_DATA[tag]
        if vr not in ("OB", "OW", "OF", "OD", "OB or OW"):
            raise DeidentificationError(f"The pixel data has VR {vr!r}.")
        length = struct.unpack(f"{order}L", reader.read(4))[0]
    start = reader.tell()
    undefined = length == _UNDEFINED_LENGTH
    if undefined:
        length = _encapsulated_length(reader)
    else:
        length = min(length, reader.size - start)
        reader.seek(start + length)
    value = DataElement(tag, vr, FileSlice(reader.name, start, length))
    value.is_undefined_length = undefined
    return value


def _dataset_encoding(reader: HeaderReader, start: int, ds: Dataset) -> tuple[bool, bool]:
    """Whether the dataset is in implicit VR, and whether it is little endian; *start* is the end of the file meta.

    The file meta may state one VR encoding and the dataset be in the other. pydicom goes by the dataset's first
    element, so this does too: read by the wrong one, the pixel data would swallow the attributes behind it, which would
    then be stored as they came. *reader* is left where it was.
    """
    stated_implicit, little_endian = ds.original_encoding
    here = reader.tell()
    reader.seek(start)
    _read_command_set_elements(reader)
    implicit = _is_implicit_vr(reader, stated_implicit, little_endian, None, is_sequence=False)
    reader.seek(here)
    return implicit, little_endian


def _read_without_pixels(reader: HeaderReader) -> Dataset:
    """The whole dataset of *reader*'s file, except that its pixel data stays on disk until it is written."""
    syntax, start = checked_transfer_syntax(reader)
    # Before anything is read by it: every element below is trusted to end where pydicom says it does.
    check_encoding(reader.name, start, syntax, reader.limit)
    if syntax == DeflatedExplicitVRLittleEndian:
        return read_partial(reader)
    ds = read_partial(reader, stop_when=_at_pixel_data)
    implicit, little_endian = _dataset_encoding(reader, start, ds)
    charset = ds.original_character_set
    while (element := _read_pixel_element(reader, implicit=implicit, little_endian=little_endian)) is not None:
        ds[element.tag] = element
        # What follows the pixels, a private group among it, is walked like the rest. By the generator, not by
        # read_dataset, which would settle the encoding again on the first element it meets.
        rest = data_element_generator(reader, implicit, little_endian, _at_pixel_data, encoding=charset)
        for raw in rest:
            ds[raw.tag] = raw
            if raw.tag == _SPECIFIC_CHARACTER_SET:
                charset = convert_encodings(ds[raw.tag].value)
                ds.set_original_encoding(*ds.original_encoding, charset)
    for tag in _PIXEL_DATA:
        if tag in ds:
            ds[tag] = correct_ambiguous_vr_element(ds[tag], ds, little_endian)
    return ds


def deidentify_file(
    source: str,
    target: str,
    *,
    key: str,
    author_id: int,
    retain_patient_characteristics: bool = False,
    max_header_size: int | None = None,
) -> None:
    """Read the DICOM file at *source*, de-identify it and write the result to *target*.

    The keyword arguments are :func:`deidentify_dataset`'s, and *max_header_size* bounds what is read into memory
    (:class:`~plugins.dicom.reading.HeaderReader`): everything but the pixel data, which is copied from *source* while
    *target* is written. *target* must therefore not be *source*.
    """
    with HeaderReader(source, max_header_size) as reader:
        ds = _read_without_pixels(reader)
        try:
            deidentify_dataset(
                ds,
                key=key,
                author_id=author_id,
                retain_patient_characteristics=retain_patient_characteristics,
            )
            ds.save_as(target, enforce_file_format=True)
        finally:
            for tag in _PIXEL_DATA:
                if tag in ds and ds[tag].is_buffered:
                    ds[tag].value.close()
