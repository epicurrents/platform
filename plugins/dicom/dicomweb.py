"""DICOMweb search and metadata for the *dicom* plugin: the parts OHIF's ``dicomweb`` data source needs.

The endpoints in ``urls.py`` answer QIDO-RS study and series searches and WADO-RS metadata from the indexed rows;
pixels keep coming from the WADO-URI endpoint, which the OHIF configuration names as the data source's
``wadoUriRoot``. The one exception is an object whose content is its header rather than its pixels, a segmentation,
parametric map, structure set or structured report (``HEADER_SOP_CLASSES``): OHIF reads its segments, references and
per-frame positions from the metadata, so that metadata also carries the stored file's header, without pixel or
other bulk data. It is the file WADO-URI serves the same caller, so the header adds nothing the caller could not
already read. This module holds what the endpoints share: which studies a caller may list, how a UID resolves to one
of them, the QIDO matching rules, and the DICOM JSON encoding.

A ``StudyInstanceUID`` is unique per author, not globally: two users who upload the same study hold two copies.
With de-identification on the copies carry different UIDs, since the pass replaces a UID under its author's own
key, so one UID names one copy; stored as uploaded, the copies share the source UID. Nothing here relies on either.
DICOMweb addresses a study by UID alone, so a UID resolves to the caller's own copy, then to the lowest-keyed copy
the study listing shows them, then to the lowest-keyed copy they can read by any route (an attached parent
included). The search applies the same preference when it collapses copies to one row per UID, which is what keeps
the study a list row names and the study that opens the same one.
"""

import logging
import math
import os
from itertools import batched

import pydicom
from django.conf import settings
from django.contrib.contenttypes.models import ContentType
from django.db.models import Count, Prefetch, Q
from pydicom.datadict import dictionary_VR
from pydicom.dataset import Dataset
from pydicom.multival import MultiValue
from pydicom.valuerep import IS, DSfloat

from epicurrents.listings import READ_PAGE_CHUNK
from epicurrents.models import AccessRight
from epicurrents.permissions import can_read_object, get_read_access_results
from plugins.dicom.models import DicomInstance, DicomSeries, DicomStudy

# QIDO study search parameters this endpoint matches on. Any other attribute is
# ignored rather than refused, as the standard allows a server to do.
STUDY_FILTERS = (
    "StudyInstanceUID",
    "PatientName",
    "PatientID",
    "AccessionNumber",
    "StudyDescription",
    "StudyDate",
    "ModalitiesInStudy",
)

_TEXT_FIELDS = {
    "PatientName": "patient_name",
    "PatientID": "patient_id",
    "AccessionNumber": "accession_number",
    "StudyDescription": "study_description",
}

logger = logging.getLogger(__name__)

#: SOP classes whose content is their header, which OHIF's handlers read from the instance metadata: the segment
#: definitions and per-frame positions of a segmentation or parametric map, the contours of a structure set, the
#: content tree of a structured report. The indexed attributes alone leave OHIF reporting the class unsupported.
HEADER_SOP_CLASSES = frozenset(
    {
        "1.2.840.10008.5.1.4.1.1.66.4",  # Segmentation Storage
        "1.2.840.10008.5.1.4.1.1.66.7",  # Label Map Segmentation Storage
        "1.2.840.10008.5.1.4.1.1.30",  # Parametric Map Storage
        "1.2.840.10008.5.1.4.1.1.481.3",  # RT Structure Set Storage
        "1.2.840.10008.5.1.4.1.1.88.11",  # Basic Text SR
        "1.2.840.10008.5.1.4.1.1.88.22",  # Enhanced SR
        "1.2.840.10008.5.1.4.1.1.88.33",  # Comprehensive SR
        "1.2.840.10008.5.1.4.1.1.88.34",  # Comprehensive 3D SR
    }
)

# Pixel data stays behind WADO-URI, and so does every other binary value: the metadata describes, it does not carry.
_BULK_VRS = frozenset({"OB", "OD", "OF", "OL", "OV", "OW", "UN"})


def _held_study_keys(user, keys=None):
    """The ids, as text, of the studies *user* holds an active, standing direct read row on, their own or a group's.

    *keys* narrows the answer to those ids. A study with such a row is decided by it, since the resolver asks no
    extension about an object a direct row matches, so a study both held and granted is read by its row.
    """
    from epicurrents.permissions import ROW_FIELDS, settle_rows

    held = AccessRight.objects.active().for_target(user).filter(content_type=_study_content_type(), can_read=True)
    if keys is not None:
        held = held.filter(object_id__in=keys)
    rows = list(held.values(*ROW_FIELDS))
    # A row that no longer stands decides nothing: the resolver passes over it to the extensions.
    effects = settle_rows(_study_content_type(), rows)
    return {str(row["object_id"]) for row in rows if row["pk"] in effects}


def _study_content_type():
    return ContentType.objects.get_for_model(DicomStudy, for_concrete_model=False)


def listed_studies(user):
    """Return the active studies the caller's study listing shows: owned, or read by a direct grant.

    A direct grant is a row on the study targeting the caller or one of their groups. The studies holding one are
    decided through ``get_read_access_results``, a chunk at a time, so the listing agrees with the per-object check
    on which row's terms apply and on the plugin's terms refusal (``apps.py``): a grant carrying ``apply_middleware``
    lists no study stored without the header pass. A study read only through its attachment holds no row and is left
    out, to surface through its parent.
    """
    qs = DicomStudy.objects.filter(deleted_at__isnull=True)
    if user.is_superuser:
        return qs
    # Keys as integers: object_id is text, and PostgreSQL refuses bigint IN (varchar subquery). Only the spelling a
    # study's key is written in counts: the resolver matches a row by that text, so a row under another spelling
    # ("07") grants nothing and would leave its study to be decided by an extension, which this listing leaves out.
    held = [int(key) for key in _held_study_keys(user) if key.isascii() and key.isdigit() and str(int(key)) == key]
    listed: set[int] = set()
    for chunk in batched(qs.filter(pk__in=held).exclude(author=user).iterator(), READ_PAGE_CHUNK):
        granted = get_read_access_results(user, chunk)
        listed |= {study.pk for study in chunk if str(study.pk) in granted}
    return qs.filter(Q(author=user) | Q(pk__in=listed))


def named_copy(user, copy_hash: str) -> DicomStudy | None:
    """Return the study a request names by hash (*copy_hash*), or None when it is gone or the caller may not read it."""
    study = DicomStudy.objects.filter(content_hash=copy_hash, deleted_at__isnull=True).first()
    if study is None or not (user.is_superuser or can_read_object(user, study)):
        return None
    return study


def resolve_study(user, study_uid: str, copy: DicomStudy | None = None) -> DicomStudy | None:
    """Return the copy of *study_uid* the caller reaches, or None when there is none they may read.

    *copy* is the study the page was opened on (``named_copy``), which is the answer for its own UID whoever else
    holds one under it. Without it the UID alone decides, and any author's copy may be the one.
    """
    if copy is not None and copy.study_instance_uid == study_uid:
        return copy
    copies = list(DicomStudy.objects.filter(study_instance_uid=study_uid, deleted_at__isnull=True).order_by("pk"))
    own = next((s for s in copies if s.author_id == user.pk), None)
    if own is not None or not copies:
        return own
    if user.is_superuser:
        return copies[0]
    granted = get_read_access_results(user, copies)
    readable = [s for s in copies if str(s.pk) in granted]
    if len(readable) < 2:
        return next(iter(readable), None)
    # Among several copies the one the study listing shows comes first, which is the one held on a direct row.
    held = _held_study_keys(user, [str(s.pk) for s in readable])
    return next((s for s in readable if str(s.pk) in held), readable[0])


def one_per_uid(user, studies) -> list[DicomStudy]:
    """Collapse copies of the same study to the one ``resolve_study`` would open for the caller."""
    chosen: dict[str, DicomStudy] = {}
    for study in sorted(studies, key=lambda s: s.pk):
        current = chosen.get(study.study_instance_uid)
        if current is None or (study.author_id == user.pk and current.author_id != user.pk):
            chosen[study.study_instance_uid] = study
    return list(chosen.values())


def _text_pattern(value: str) -> str | None:
    """Return the substring a QIDO text match asks for, or None for a match-everything value.

    OHIF wraps a typed filter in ``*`` when the source supports wildcards; a
    value with ``*`` or ``?`` anywhere else is matched on its literal parts.
    """
    stripped = value.replace("?", "*").strip("*")
    if not stripped:
        return None
    return max(stripped.split("*"), key=len)


def _date_range(value: str) -> tuple[str, str] | None:
    """Parse a QIDO date or date range (``YYYYMMDD``, ``YYYYMMDD-YYYYMMDD``, open at either end)."""
    value = value.strip()
    if not value:
        return None
    if "-" not in value:
        return value, value
    start, _, end = value.partition("-")
    return start.strip() or "00000000", end.strip() or "99999999"


def _split(value: str) -> list[str]:
    """Split a multi-valued query parameter, accepting both the DICOM backslash and a comma."""
    return [v.strip() for v in value.replace("\\", ",").split(",") if v.strip()]


def search_studies(user, params, copy: DicomStudy | None = None) -> list[DicomStudy]:
    """Return one copy per study the caller may list, filtered by the QIDO parameters in *params*.

    Where the page was opened on a *copy*, no other study under its UID is listed in its place, and a search naming
    that UID finds it even when the caller reads it only through its attachment or a dataset.
    """
    qs = listed_studies(user)
    uids = _split(params.get("StudyInstanceUID", ""))
    if copy is not None:
        qs = qs.exclude(Q(study_instance_uid=copy.study_instance_uid) & ~Q(pk=copy.pk))
        if copy.study_instance_uid in uids:
            qs = qs | DicomStudy.objects.filter(pk=copy.pk)
    if params.get("StudyInstanceUID"):
        qs = qs.filter(study_instance_uid__in=uids)
    for key, field in _TEXT_FIELDS.items():
        pattern = _text_pattern(params.get(key, ""))
        if pattern:
            qs = qs.filter(**{f"{field}__icontains": pattern})
    date_range = _date_range(params.get("StudyDate", ""))
    if date_range:
        qs = qs.filter(study_date__gte=date_range[0], study_date__lte=date_range[1])
    studies = list(qs)
    wanted = set(_split(params.get("ModalitiesInStudy", "")))
    if wanted:
        studies = [s for s in studies if wanted & set(_split(s.modalities))]
    return sorted(one_per_uid(user, studies), key=lambda s: (s.study_date, s.study_time), reverse=True)


def _finite_numbers(values) -> bool:
    """Return True when every DS / IS value parses as a finite number."""
    for value in values if isinstance(values, (list, tuple)) else [values]:
        try:
            if not math.isfinite(float(value)):
                return False
        except (TypeError, ValueError):
            return False
    return True


def to_json(attributes: dict) -> dict:
    """Encode keyword → value pairs as DICOM JSON, leaving out every empty or unusable value.

    pydicom supplies each keyword's VR and the JSON form of its type: person
    names become ``{"Alphabetic": …}``, DS and IS strings become numbers. A
    value that does not parse for its VR is dropped on its own, rather than
    failing the response — one malformed header must not make a study
    unloadable. That includes ``NaN`` and ``inf``, which parse but encode to
    JSON no browser accepts.
    """
    ds = Dataset()
    for keyword, value in attributes.items():
        if value is None or value == "" or value == []:
            continue
        if dictionary_VR(keyword) in ("DS", "IS") and not _finite_numbers(value):
            continue
        try:
            setattr(ds, keyword, value)
        except (TypeError, ValueError):
            continue
    return ds.to_json_dict()


def _study_attributes(study: DicomStudy) -> dict:
    return {
        "StudyInstanceUID": study.study_instance_uid,
        "StudyDate": study.study_date,
        "StudyTime": study.study_time,
        "StudyDescription": study.study_description,
        "AccessionNumber": study.accession_number,
        "PatientName": study.patient_name,
        "PatientID": study.patient_id,
        "PatientBirthDate": study.patient_birth_date,
        "PatientSex": study.patient_sex,
        "PatientAge": study.patient_age,
    }


def _series_attributes(series: DicomSeries) -> dict:
    return {
        "SeriesInstanceUID": series.series_instance_uid,
        "Modality": series.modality,
        "SeriesNumber": series.series_number,
        "SeriesDescription": series.series_description,
        "SeriesDate": series.series_date,
        "SliceThickness": series.slice_thickness,
    }


def _ready_instances(series: DicomSeries):
    return series.instances.filter(status=DicomInstance.Status.READY)


def series_with_counts(study: DicomStudy) -> list[DicomSeries]:
    """Return the series of *study* in their listing order, each with its ready-instance count as ``ready_instances``.

    One query for the study, where a count per series is one each.
    """
    ready = Count("instances", filter=Q(instances__status=DicomInstance.Status.READY))
    return list(study.series.annotate(ready_instances=ready))


def study_json(study: DicomStudy, series_count: int) -> dict:
    """Return the QIDO-RS study-level response object for *study*, which holds *series_count* series."""
    return to_json(
        {
            **_study_attributes(study),
            "ModalitiesInStudy": _split(study.modalities),
            "NumberOfStudyRelatedSeries": str(series_count),
            "NumberOfStudyRelatedInstances": str(study.num_instances),
        }
    )


def studies_json(studies: list[DicomStudy]) -> list[dict]:
    """Return the QIDO-RS study-level response objects for *studies*, counting their series in one query."""
    counts = dict(
        DicomSeries.objects.filter(study__in=[s.pk for s in studies])
        .order_by()
        .values_list("study_id")
        .annotate(n=Count("pk"))
    )
    return [study_json(study, counts.get(study.pk, 0)) for study in studies]


def series_json(series: DicomSeries, study: DicomStudy) -> dict:
    """Return the QIDO-RS series-level response object for *series* of *study*, as ``series_with_counts`` returns it."""
    return to_json(
        {
            **_series_attributes(series),
            "StudyInstanceUID": study.study_instance_uid,
            "NumberOfSeriesRelatedInstances": str(series.ready_instances),
        }
    )


def file_header(inst: DicomInstance) -> Dataset | None:
    """Return the stored file's header for *inst* when its SOP class is in ``HEADER_SOP_CLASSES``, else None.

    Pixel data is never read, binary values are removed at every depth and private attributes are dropped, so what
    is returned is the descriptive header alone. A file that is missing or does not parse yields None and a logged
    warning rather than an error: one unreadable object must not make the whole study unloadable, and the indexed
    attributes still describe it.
    """
    if inst.sop_class_uid not in HEADER_SOP_CLASSES:
        return None
    path = os.path.join(getattr(settings, "DICOM_UPLOAD_PATH", "/data/dicom"), inst.stored_name)
    try:
        ds = pydicom.dcmread(path, stop_before_pixels=True)
    except Exception:  # pydicom raises a range of types for a damaged file; each means "no header".
        logger.warning("DICOM header unreadable: instance_pk=%s", inst.pk, exc_info=True)
        return None
    ds.remove_private_tags()

    def drop_bulk(dataset, element):
        if element.VR in _BULK_VRS:
            del dataset[element.tag]

    ds.walk(drop_bulk)
    return ds


def naturalised(inst: DicomInstance, ds: Dataset) -> dict:
    """Return the header *ds* of *inst* in the naturalised form OHIF's ``dicomjson`` source reads.

    Keyword keys, sequences as lists of items, multi-valued attributes as lists and numeric strings as numbers, as
    dcmjs naturalises a dataset. An attribute without a dictionary keyword, or with no usable value, is left out. A
    header that cannot be converted yields an empty dict and a logged warning, as an unreadable file does.
    """
    try:
        return _naturalise(ds)
    except Exception:  # A value pydicom read but cannot convert; the indexed attributes still describe the object.
        logger.warning("DICOM header not convertible: instance_pk=%s", inst.pk, exc_info=True)
        return {}


def _naturalise(ds: Dataset) -> dict:
    out = {}
    for element in ds:
        if not element.keyword or element.value is None or element.value == "":
            continue
        if element.VR == "SQ":
            out[element.keyword] = [_naturalise(item) for item in element.value]
            continue
        values = list(element.value) if isinstance(element.value, MultiValue) else [element.value]
        converted = [v for v in (_natural(value) for value in values) if v is not None]
        if converted:
            out[element.keyword] = converted if len(converted) > 1 else converted[0]
    return out


def _natural(value):
    if isinstance(value, IS):
        return int(value)
    if isinstance(value, DSfloat):
        return float(value) if math.isfinite(float(value)) else None
    if isinstance(value, (int, float)):
        return value
    return str(value)


def instance_json(inst: DicomInstance, series: DicomSeries, study: DicomStudy) -> dict:
    """Return the WADO-RS metadata object for *inst*: the study, series and instance attributes OHIF reads.

    An instance whose SOP class is in ``HEADER_SOP_CLASSES`` also carries its file's header. The indexed attributes
    are laid over it, so the study and series a listing shows are the ones the metadata names. A header that does not
    encode, a malformed numeric string for one, leaves the indexed attributes alone, as an unreadable file does.
    """
    indexed = _indexed_json(inst, series, study)
    header = file_header(inst)
    if header is None:
        return indexed
    try:
        encoded = header.to_json_dict()
    except Exception:  # pydicom raises ValueError and TypeError alike for a value it read but cannot encode.
        logger.warning("DICOM header not encodable: instance_pk=%s", inst.pk, exc_info=True)
        return indexed
    return {**encoded, **indexed}


def _indexed_json(inst: DicomInstance, series: DicomSeries, study: DicomStudy) -> dict:
    return to_json(
        {
            **_study_attributes(study),
            **_series_attributes(series),
            "SOPClassUID": inst.sop_class_uid,
            "SOPInstanceUID": inst.sop_instance_uid,
            "InstanceNumber": inst.instance_number,
            "Rows": inst.rows,
            "Columns": inst.columns,
            "BitsAllocated": inst.bits_allocated,
            "BitsStored": inst.bits_stored,
            "HighBit": inst.high_bit,
            "PixelRepresentation": inst.pixel_representation,
            "SamplesPerPixel": inst.samples_per_pixel,
            "PhotometricInterpretation": inst.photometric_interpretation,
            "PixelSpacing": inst.pixel_spacing or [],
            "ImageOrientationPatient": inst.image_orientation_patient or [],
            "ImagePositionPatient": inst.image_position_patient or [],
            "ImageType": inst.image_type or [],
            "FrameOfReferenceUID": inst.frame_of_reference_uid,
            "WindowCenter": inst.window_center,
            "WindowWidth": inst.window_width,
            "RescaleSlope": inst.rescale_slope,
            "RescaleIntercept": inst.rescale_intercept,
            "NumberOfFrames": str(inst.number_of_frames) if inst.number_of_frames else None,
        }
    )


def series_metadata(series: DicomSeries, study: DicomStudy) -> list[dict]:
    """Return WADO-RS metadata for every ready instance of *series*, a series of *study*."""
    return [instance_json(inst, series, study) for inst in _ready_instances(series)]


def study_metadata(study: DicomStudy) -> list[dict]:
    """Return WADO-RS metadata for every ready instance of *study*, series by series, from two queries."""
    ready = Prefetch("instances", queryset=DicomInstance.objects.filter(status=DicomInstance.Status.READY))
    return [
        instance_json(inst, series, study)
        for series in study.series.prefetch_related(ready)
        for inst in series.instances.all()
    ]
